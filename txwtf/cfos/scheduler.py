"""
CFOS Scheduler: Process-like Scheduling for CFOS Stackless Evaluators

This module provides an operating system-like process scheduler for running
multiple CFOS scripts concurrently using the stackless evaluators.

Key Features:
- Process management with PIDs, names, and status tracking
- Scheduling policies: round-robin, priority-based (Unix nice-style)
- Process control: pause, resume, kill
- Signal handling with custom signal handlers defined in CFOS scripts
- Thread/coroutine-safe API for submitting and controlling processes
- Scheduler loop with configurable step delay

Usage (Sync):
    from txwtf.cfos.scheduler import CFOSScheduler
    from txwtf.cfos.script import StacklessCFOSScriptEvaluator

    evaluator = StacklessCFOSScriptEvaluator()
    scheduler = CFOSScheduler(evaluator)

    # Submit scripts
    pid1 = scheduler.execute('(+ 1 2 3)', name='addition')
    pid2 = scheduler.execute('(* 4 5)', name='multiply', priority=-5)

    # Run scheduler loop in background thread
    import threading
    thread = threading.Thread(target=scheduler.run, daemon=True)
    thread.start()

    # Or step manually
    while scheduler.has_running_processes():
        scheduler.step()

Usage (Async):
    from txwtf.cfos.scheduler import AsyncCFOSScheduler
    from txwtf.cfos.script import AsyncStacklessCFOSScriptEvaluator

    evaluator = AsyncStacklessCFOSScriptEvaluator()
    scheduler = AsyncCFOSScheduler(evaluator)

    pid = scheduler.execute('(+ 1 2)', name='calc')
    await scheduler.run()
"""

import threading
import asyncio
import time
import copy
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Callable, Union
from enum import Enum

from .script import (
    StacklessCFOSScriptEvaluator,
    AsyncStacklessCFOSScriptEvaluator,
    EvaluatorState,
    EvalFrame,
    Symbol,
    Closure,
    EvaluationStats,
    _serialize_expr,
    _deserialize_expr,
)


class ProcessStatus(Enum):
    """Status of a CFOS process."""

    READY = "ready"  # Ready to run
    RUNNING = "running"  # Currently being stepped
    PAUSED = "paused"  # Paused by user
    WAITING = "waiting"  # Waiting for signal or I/O
    TERMINATED = "terminated"  # Finished execution
    KILLED = "killed"  # Killed by user


class SchedulingPolicy(Enum):
    """Scheduling policy for the scheduler."""

    ROUND_ROBIN = "round_robin"  # Equal time slices for all processes
    PRIORITY = "priority"  # Priority-based (nice value)
    PRIORITY_RR = "priority_rr"  # Priority with round-robin within same priority


@dataclass
class CFOSProcess:
    """
    Represents a CFOS process managed by the scheduler.

    Similar to an OS process, tracks execution state, scheduling metadata,
    and signal handling configuration.
    """

    pid: int  # Process ID
    name: str  # Human-readable name
    state: EvaluatorState  # Evaluator state (stack, result, etc.)
    status: ProcessStatus = ProcessStatus.READY
    priority: int = 0  # Nice value: -20 (high) to 19 (low), 0 = normal
    uid: int = 0  # User ID (0 = root/system)
    gid: int = 0  # Group ID (0 = root/system)
    max_steps: Optional[int] = None  # Maximum steps allowed (None = unlimited)
    timeout: Optional[float] = (
        None  # Maximum elapsed time in seconds (None = unlimited)
    )
    signal_handlers: Dict[str, Any] = field(
        default_factory=dict
    )  # signal -> handler expr
    pending_signals: List[str] = field(default_factory=list)
    create_time: float = field(default_factory=time.time)
    exit_code: Any = None  # Result when terminated
    exit_error: Optional[Exception] = None  # Error if terminated with exception
    on_complete: Optional[Callable] = None  # Callback when process completes
    _saved_frame: Optional[EvalFrame] = None  # Saved frame during signal handling
    _in_signal_handler: bool = False  # Currently in signal handler

    def get_stats(self) -> EvaluationStats:
        """Get process execution statistics."""
        return self.state.get_stats()

    def get_step_count(self) -> int:
        """Get current step count."""
        return self.state.stats.get_step_count()

    def get_global_env(self) -> Dict:
        """Get global environment variables."""
        return self.state.global_env.copy()

    def get_local_env(self) -> Optional[Dict]:
        """Get current local environment (from top stack frame)."""
        if self.state.stack:
            env = self.state.stack[-1].env
            # Filter out __outer__ to avoid circular refs in display
            return {k: v for k, v in env.items() if k != "__outer__"}
        return None

    def get_stack_depth(self) -> int:
        """Get current stack depth."""
        return len(self.state.stack)

    def get_current_expr(self) -> Any:
        """Get current expression being evaluated."""
        if self.state.stack:
            return self.state.stack[-1].expr
        return None

    def get_current_phase(self) -> Optional[str]:
        """Get current evaluation phase."""
        if self.state.stack:
            return self.state.stack[-1].phase
        return None

    def to_dict(self) -> dict:
        """Serialize process info to dictionary (summary only, not full state)."""
        return {
            "pid": self.pid,
            "name": self.name,
            "status": self.status.value,
            "priority": self.priority,
            "uid": self.uid,
            "gid": self.gid,
            "max_steps": self.max_steps,
            "timeout": self.timeout,
            "step_count": self.get_step_count(),
            "stack_depth": self.get_stack_depth(),
            "current_phase": self.get_current_phase(),
            "create_time": self.create_time,
            "elapsed_time": self.get_stats().get_elapsed_time(),
            "done": self.state.done,
            "result": self.state.result if self.state.done else None,
            "pending_signals": list(self.pending_signals),
            "in_signal_handler": self._in_signal_handler,
        }

    def serialize(self) -> dict:
        """
        Serialize the complete process state for persistence.

        This includes the full EvaluatorState, allowing the process to be
        deserialized and resumed on another machine.

        Returns:
            Dictionary with complete serialized process state
        """
        return {
            "pid": self.pid,
            "name": self.name,
            "state": self.state.to_dict(),
            "status": self.status.value,
            "priority": self.priority,
            "uid": self.uid,
            "gid": self.gid,
            "max_steps": self.max_steps,
            "timeout": self.timeout,
            "signal_handlers": {
                sig: _serialize_expr(handler)
                for sig, handler in self.signal_handlers.items()
            },
            "pending_signals": list(self.pending_signals),
            "create_time": self.create_time,
            "exit_code": _serialize_expr(self.exit_code),
            "exit_error": str(self.exit_error) if self.exit_error else None,
            "_in_signal_handler": self._in_signal_handler,
            "_saved_frame": (
                self._saved_frame.to_dict({}) if self._saved_frame else None
            ),
        }

    @staticmethod
    def deserialize(data: dict) -> "CFOSProcess":
        """
        Deserialize a process from a serialized dictionary.

        Args:
            data: Serialized process data from serialize()

        Returns:
            Reconstructed CFOSProcess instance
        """
        process = CFOSProcess(
            pid=data["pid"],
            name=data["name"],
            state=EvaluatorState.from_dict(data["state"]),
            status=ProcessStatus(data["status"]),
            priority=data["priority"],
            uid=data.get("uid", 0),
            gid=data.get("gid", 0),
            max_steps=data.get("max_steps"),
            timeout=data.get("timeout"),
            signal_handlers={
                sig: _deserialize_expr(handler)
                for sig, handler in data["signal_handlers"].items()
            },
            pending_signals=list(data["pending_signals"]),
            create_time=data["create_time"],
            exit_code=_deserialize_expr(data["exit_code"]),
            exit_error=Exception(data["exit_error"]) if data["exit_error"] else None,
        )
        process._in_signal_handler = data.get("_in_signal_handler", False)
        if data.get("_saved_frame"):
            process._saved_frame = EvalFrame.from_dict(data["_saved_frame"], {})
        return process


class CFOSScheduler:
    """
    Process scheduler for synchronous stackless CFOS evaluator.

    Manages multiple CFOS scripts as processes with scheduling policies,
    signal handling, and process control.

    Thread-safe: All public methods can be called from any thread.
    """

    def __init__(
        self,
        evaluator: StacklessCFOSScriptEvaluator,
        policy: Union[SchedulingPolicy, str] = SchedulingPolicy.ROUND_ROBIN,
    ):
        """
        Initialize the scheduler.

        Args:
            evaluator: The stackless evaluator to use for all processes
            policy: Scheduling policy ('round_robin', 'priority', 'priority_rr')
        """
        self._evaluator = evaluator
        if isinstance(policy, str):
            policy = SchedulingPolicy(policy)
        self._policy = policy

        self._processes: Dict[int, CFOSProcess] = {}
        self._next_pid = 1
        self._current_pid: Optional[int] = None
        self._rr_index = 0  # Round-robin index

        self._lock = threading.RLock()  # Reentrant lock for thread safety
        self._condition = threading.Condition(self._lock)  # For blocking wait
        self._running = False
        self._stop_requested = False

        # Scheduler statistics
        self._total_steps = 0
        self._scheduler_start_time: Optional[float] = None

    # === Process Submission ===

    def execute(
        self,
        script: str,
        name: str = None,
        priority: int = 0,
        uid: int = 0,
        gid: int = 0,
        max_steps: int = None,
        timeout: float = None,
        env: dict = None,
        signal_handlers: dict = None,
        on_complete: Callable = None,
    ) -> int:
        """
        Submit a CFOS script for execution.

        Args:
            script: The CFOS script to execute
            name: Human-readable name for the process
            priority: Nice value (-20 to 19, lower = higher priority)
            uid: User ID for the process (default 0 = root/system)
            gid: Group ID for the process (default 0 = root/system)
            max_steps: Maximum steps allowed for this process (None = unlimited)
            timeout: Maximum elapsed time in seconds (None = unlimited)
            env: Initial environment variables
            signal_handlers: Dict of signal name -> handler expression
            on_complete: Callback function(result) when process completes

        Returns:
            Process ID (PID)
        """
        with self._lock:
            pid = self._next_pid
            self._next_pid += 1

            if name is None:
                name = f"process-{pid}"

            # Create evaluator state
            state = self._evaluator.create_state(script, env)

            # Clamp priority to valid range
            priority = max(-20, min(19, priority))

            # Parse signal handlers if provided as strings
            parsed_handlers = {}
            if signal_handlers:
                for sig, handler in signal_handlers.items():
                    if isinstance(handler, str):
                        parsed_handlers[sig] = self._evaluator.parse(handler)
                    else:
                        parsed_handlers[sig] = handler

            process = CFOSProcess(
                pid=pid,
                name=name,
                state=state,
                priority=priority,
                uid=uid,
                gid=gid,
                max_steps=max_steps,
                timeout=timeout,
                signal_handlers=parsed_handlers,
                on_complete=on_complete,
            )

            self._processes[pid] = process
            self._condition.notify_all()  # Wake up any blocking step() calls
            return pid

    # === Scheduling ===

    def step(self, concurrency: int = 1, block: bool = False) -> int:
        """
        Execute steps on scheduled processes.

        Args:
            concurrency: Number of processes to step in parallel.
                        1 = sequential (default), >1 = parallel execution
            block: If True, block until a process is available to execute.
                   If False (default), return immediately with 0 if no processes.
                   Blocking can be interrupted by calling stop().

        Returns:
            Number of steps executed (0 if no runnable processes and not blocking,
            or if stop was requested while blocking)
        """
        if block:
            with self._condition:
                while self.get_runnable_count() == 0 and not self._stop_requested:
                    self._condition.wait()
                if self._stop_requested:
                    return 0

        if concurrency <= 1:
            return self._step_single()
        else:
            return self._step_parallel(concurrency)

    def _step_single(self) -> int:
        """Execute a single step on one process."""
        with self._lock:
            process = self._select_process()
            if process is None:
                return 0

            self._current_pid = process.pid
            process.status = ProcessStatus.RUNNING

            # Start stats if first step
            if process.state.stats.get_start_time() is None:
                process.state.stats._start()

        # Execute step outside of lock for better concurrency
        self._execute_process_step(process)

        with self._lock:
            self._current_pid = None

        return 1

    def _step_parallel(self, concurrency: int) -> int:
        """Execute steps on multiple processes in parallel."""
        # Select processes to run
        with self._lock:
            processes = self._select_processes(concurrency)
            if not processes:
                return 0

            for process in processes:
                process.status = ProcessStatus.RUNNING
                if process.state.stats.get_start_time() is None:
                    process.state.stats._start()

        # Execute steps in parallel using ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = {
                executor.submit(self._execute_process_step, p): p for p in processes
            }

            # Wait for all to complete
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass  # Errors handled in _execute_process_step

        return len(processes)

    def _execute_process_step(self, process: CFOSProcess):
        """Execute a single step on a process and update its status."""
        try:
            # Check for pending signals first
            if process.pending_signals and not process._in_signal_handler:
                self._handle_signal(process)
            else:
                self._evaluator.step(process.state)

                # Check if returning from signal handler
                if process._in_signal_handler and process.state.done:
                    self._restore_from_signal(process)
        except Exception as e:
            with self._lock:
                process.status = ProcessStatus.TERMINATED
                process.exit_error = e
                process.state.stats._complete()
            return

        with self._lock:
            self._total_steps += 1

            # Check if process has exceeded its step limit
            if process.max_steps is not None:
                if process.get_step_count() >= process.max_steps:
                    process.status = ProcessStatus.TERMINATED
                    process.exit_code = None
                    process.exit_error = RuntimeError(
                        f"Process {process.pid} exceeded max_steps limit ({process.max_steps})"
                    )
                    process.state.stats._complete()
                    return

            # Check if process has exceeded its timeout
            if process.timeout is not None:
                elapsed = process.get_stats().get_elapsed_time()
                if elapsed is not None and elapsed >= process.timeout:
                    process.status = ProcessStatus.TERMINATED
                    process.exit_code = None
                    process.exit_error = TimeoutError(
                        f"Process {process.pid} exceeded timeout ({process.timeout}s)"
                    )
                    process.state.stats._complete()
                    return

            if process.state.done and not process._in_signal_handler:
                process.status = ProcessStatus.TERMINATED
                process.exit_code = process.state.result
                process.state.stats._complete()

                # Call completion callback
                if process.on_complete:
                    try:
                        process.on_complete(process.exit_code)
                    except Exception:
                        pass  # Don't let callback errors affect scheduler
            else:
                process.status = ProcessStatus.READY

    def _select_processes(self, count: int) -> List[CFOSProcess]:
        """Select multiple processes to run based on scheduling policy."""
        runnable = [
            p
            for p in self._processes.values()
            if p.status in (ProcessStatus.READY, ProcessStatus.RUNNING)
            and not p.state.done
        ]

        if not runnable:
            return []

        # Limit to available processes
        count = min(count, len(runnable))

        if self._policy == SchedulingPolicy.ROUND_ROBIN:
            # Round-robin: select 'count' processes starting from current index
            selected = []
            for _ in range(count):
                self._rr_index = self._rr_index % len(runnable)
                selected.append(runnable[self._rr_index])
                self._rr_index += 1
                # Remove selected to avoid duplicates
                runnable = [p for p in runnable if p not in selected]
                if not runnable:
                    break
            return selected

        elif self._policy == SchedulingPolicy.PRIORITY:
            # Priority: select 'count' highest priority processes
            sorted_procs = sorted(runnable, key=lambda p: p.priority)
            return sorted_procs[:count]

        elif self._policy == SchedulingPolicy.PRIORITY_RR:
            # Priority with round-robin within same priority
            min_priority = min(p.priority for p in runnable)
            same_priority = [p for p in runnable if p.priority == min_priority]

            # If we can fill from highest priority, do so
            if len(same_priority) >= count:
                selected = []
                for _ in range(count):
                    self._rr_index = self._rr_index % len(same_priority)
                    selected.append(same_priority[self._rr_index])
                    self._rr_index += 1
                    same_priority = [p for p in same_priority if p not in selected]
                    if not same_priority:
                        break
                return selected
            else:
                # Take all from highest priority, then fill from lower
                sorted_procs = sorted(runnable, key=lambda p: p.priority)
                return sorted_procs[:count]

        return runnable[:count]

    def _select_process(self) -> Optional[CFOSProcess]:
        """Select next process to run based on scheduling policy."""
        processes = self._select_processes(1)
        return processes[0] if processes else None

    # === Signal Handling ===

    def send_signal(self, pid: int, signal: str) -> bool:
        """
        Send a signal to a process.

        The signal handler (if defined) will run before the next evaluation step.

        Args:
            pid: Process ID
            signal: Signal name (e.g., 'SIGUSR1', 'SIGTERM')

        Returns:
            True if signal was queued, False if process not found
        """
        with self._lock:
            if pid not in self._processes:
                return False

            process = self._processes[pid]

            # SIGKILL cannot be caught
            if signal == "SIGKILL":
                self.kill(pid)
                return True

            process.pending_signals.append(signal)
            return True

    def _handle_signal(self, process: CFOSProcess):
        """Handle a pending signal by running its handler."""
        signal = process.pending_signals.pop(0)

        if signal not in process.signal_handlers:
            # No handler - ignore signal (or could use default behavior)
            return

        handler_expr = process.signal_handlers[signal]

        # Save current state
        process._saved_frame = process.state.stack[-1] if process.state.stack else None
        process._in_signal_handler = True

        # Replace stack with signal handler
        # Create a new frame for the handler with access to current env
        handler_env = process.state.global_env.copy()
        handler_env["__signal__"] = signal

        process.state.stack = [EvalFrame(expr=handler_expr, env=handler_env)]
        process.state.done = False

    def _restore_from_signal(self, process: CFOSProcess):
        """Restore process state after signal handler completes."""
        process._in_signal_handler = False

        if process._saved_frame:
            # Restore the saved stack
            process.state.stack = [process._saved_frame]
            process.state.done = False
            process._saved_frame = None
        else:
            # Original evaluation was done, keep it done
            process.state.done = True

    # === Scheduler Loop ===

    def run(
        self,
        delay: float = 0.0,
        max_steps: int = None,
        max_time: float = None,
        concurrency: int = 1,
    ) -> Dict[int, Any]:
        """
        Run the scheduler loop until all processes complete or limits reached.

        This method blocks until completion. For background execution,
        run it in a separate thread.

        Args:
            delay: Delay between steps in seconds (0.0 = no delay)
            max_steps: Maximum total steps to execute (None = unlimited)
            max_time: Maximum time to run in seconds (None = unlimited)
            concurrency: Number of processes to step in parallel per iteration.
                        1 = sequential (default), >1 = parallel execution

        Returns:
            Dict mapping PID to result for all terminated processes
        """
        with self._lock:
            self._running = True
            self._stop_requested = False
            self._scheduler_start_time = time.time()

        steps = 0
        try:
            while True:
                with self._lock:
                    if self._stop_requested:
                        break
                    if not self.has_running_processes():
                        break

                if max_steps and steps >= max_steps:
                    break
                if max_time and (time.time() - self._scheduler_start_time) >= max_time:
                    break

                stepped = self.step(concurrency)
                if stepped > 0:
                    steps += stepped
                    if delay > 0:
                        time.sleep(delay)
                else:
                    # No runnable processes - check if all are paused or waiting
                    # If so, we need to either wait or break to avoid busy loop
                    if self.get_runnable_count() == 0:
                        # All processes are either paused, waiting, or terminated
                        # Break to avoid infinite loop - caller can resume and call run() again
                        break
                    if delay > 0:
                        time.sleep(delay)
        finally:
            with self._lock:
                self._running = False

        return self.get_results()

    def stop(self):
        """Request the scheduler loop to stop and wake up any blocking calls."""
        with self._condition:
            self._stop_requested = True
            self._condition.notify_all()

    def is_running(self) -> bool:
        """Check if scheduler loop is running."""
        with self._lock:
            return self._running

    # === Process Control ===

    def pause(self, pid: int) -> bool:
        """
        Pause a process.

        Args:
            pid: Process ID

        Returns:
            True if paused, False if not found or already paused/terminated
        """
        with self._lock:
            if pid not in self._processes:
                return False

            process = self._processes[pid]
            if process.status in (ProcessStatus.TERMINATED, ProcessStatus.KILLED):
                return False

            process.status = ProcessStatus.PAUSED
            return True

    def resume(self, pid: int) -> bool:
        """
        Resume a paused process.

        Args:
            pid: Process ID

        Returns:
            True if resumed, False if not found or not paused
        """
        with self._lock:
            if pid not in self._processes:
                return False

            process = self._processes[pid]
            if process.status != ProcessStatus.PAUSED:
                return False

            process.status = ProcessStatus.READY
            self._condition.notify_all()  # Wake up any blocking step() calls
            return True

    def kill(self, pid: int) -> bool:
        """
        Kill a process immediately.

        Args:
            pid: Process ID

        Returns:
            True if killed, False if not found or already terminated
        """
        with self._lock:
            if pid not in self._processes:
                return False

            process = self._processes[pid]
            if process.status in (ProcessStatus.TERMINATED, ProcessStatus.KILLED):
                return False

            process.status = ProcessStatus.KILLED
            process.exit_code = None
            process.state.stats._complete()
            return True

    def set_priority(self, pid: int, priority: int) -> bool:
        """
        Set process priority (nice value).

        Args:
            pid: Process ID
            priority: Nice value (-20 to 19)

        Returns:
            True if set, False if process not found
        """
        with self._lock:
            if pid not in self._processes:
                return False

            self._processes[pid].priority = max(-20, min(19, priority))
            return True

    def set_max_steps(self, pid: int, max_steps: Optional[int]) -> bool:
        """
        Set maximum steps allowed for a process.

        This can be adjusted while the process is running to dynamically
        change the step limit.

        Args:
            pid: Process ID
            max_steps: Maximum steps allowed (None = unlimited)

        Returns:
            True if set, False if process not found
        """
        with self._lock:
            if pid not in self._processes:
                return False

            self._processes[pid].max_steps = max_steps
            return True

    def set_timeout(self, pid: int, timeout: Optional[float]) -> bool:
        """
        Set maximum elapsed time allowed for a process.

        This can be adjusted while the process is running to dynamically
        change the timeout.

        Args:
            pid: Process ID
            timeout: Maximum elapsed time in seconds (None = unlimited)

        Returns:
            True if set, False if process not found
        """
        with self._lock:
            if pid not in self._processes:
                return False

            self._processes[pid].timeout = timeout
            return True

    # === Process Information ===

    def list_processes(self) -> List[dict]:
        """
        List all processes with basic info.

        Returns:
            List of process info dictionaries
        """
        with self._lock:
            return [p.to_dict() for p in self._processes.values()]

    def get_process(self, pid: int) -> Optional[CFOSProcess]:
        """
        Get a process by PID.

        Args:
            pid: Process ID

        Returns:
            CFOSProcess or None if not found
        """
        with self._lock:
            return self._processes.get(pid)

    def get_process_info(self, pid: int) -> Optional[dict]:
        """
        Get detailed process information.

        Args:
            pid: Process ID

        Returns:
            Dictionary with process info or None if not found
        """
        with self._lock:
            if pid not in self._processes:
                return None

            process = self._processes[pid]
            info = process.to_dict()

            # Add detailed state info
            info["global_env"] = self._safe_serialize(process.get_global_env())
            info["local_env"] = self._safe_serialize(process.get_local_env())
            info["current_expr"] = self._safe_serialize(process.get_current_expr())
            info["signal_handlers"] = list(process.signal_handlers.keys())

            return info

    def get_process_state(self, pid: int) -> Optional[dict]:
        """
        Get full process state (can be large).

        Args:
            pid: Process ID

        Returns:
            Serialized evaluator state or None if not found
        """
        with self._lock:
            if pid not in self._processes:
                return None

            return self._processes[pid].state.to_dict()

    def get_result(self, pid: int) -> Any:
        """
        Get result of a terminated process.

        Args:
            pid: Process ID

        Returns:
            Process result or None if not terminated
        """
        with self._lock:
            if pid not in self._processes:
                return None

            process = self._processes[pid]
            if process.status not in (ProcessStatus.TERMINATED, ProcessStatus.KILLED):
                return None

            return process.exit_code

    def get_results(self) -> Dict[int, Any]:
        """
        Get results of all terminated processes.

        Returns:
            Dict mapping PID to result
        """
        with self._lock:
            results = {}
            for pid, process in self._processes.items():
                if process.status == ProcessStatus.TERMINATED:
                    results[pid] = process.exit_code
            return results

    def has_running_processes(self) -> bool:
        """Check if there are any non-terminated processes."""
        with self._lock:
            return any(
                p.status not in (ProcessStatus.TERMINATED, ProcessStatus.KILLED)
                for p in self._processes.values()
            )

    def get_runnable_count(self) -> int:
        """Get count of runnable processes."""
        with self._lock:
            return len(
                [
                    p
                    for p in self._processes.values()
                    if p.status in (ProcessStatus.READY, ProcessStatus.RUNNING)
                    and not p.state.done
                ]
            )

    # === Scheduler Statistics ===

    def get_scheduler_stats(self) -> dict:
        """Get scheduler statistics."""
        with self._lock:
            return {
                "total_steps": self._total_steps,
                "total_processes": len(self._processes),
                "running_processes": self.get_runnable_count(),
                "terminated_processes": len(
                    [
                        p
                        for p in self._processes.values()
                        if p.status == ProcessStatus.TERMINATED
                    ]
                ),
                "paused_processes": len(
                    [
                        p
                        for p in self._processes.values()
                        if p.status == ProcessStatus.PAUSED
                    ]
                ),
                "policy": self._policy.value,
                "running": self._running,
            }

    # === Cleanup ===

    def remove_terminated(self) -> List[int]:
        """
        Remove all terminated/killed processes.

        Returns:
            List of removed PIDs
        """
        with self._lock:
            to_remove = [
                pid
                for pid, p in self._processes.items()
                if p.status in (ProcessStatus.TERMINATED, ProcessStatus.KILLED)
            ]
            for pid in to_remove:
                del self._processes[pid]
            return to_remove

    def clear(self):
        """Remove all processes and reset scheduler."""
        with self._lock:
            self._processes.clear()
            self._next_pid = 1
            self._rr_index = 0
            self._total_steps = 0

    # === Helpers ===

    def _safe_serialize(self, obj) -> Any:
        """Safely serialize an object for display/JSON."""
        if obj is None:
            return None
        if isinstance(obj, (int, float, str, bool)):
            return obj
        if isinstance(obj, Symbol):
            return f"Symbol({obj.value})"
        if isinstance(obj, Closure):
            return f"<Closure params={obj.params}>"
        if isinstance(obj, list):
            return [self._safe_serialize(item) for item in obj[:10]]  # Limit size
        if isinstance(obj, dict):
            return {k: self._safe_serialize(v) for k, v in list(obj.items())[:20]}
        return str(type(obj).__name__)

    # === Serialization ===

    def to_dict(self) -> dict:
        """
        Serialize the complete scheduler state to a dictionary.

        This includes all process states, allowing the entire scheduler
        to be saved, transmitted to another machine, and resumed exactly
        where it left off.

        Returns:
            Dictionary with complete serialized scheduler state
        """
        with self._lock:
            return {
                "version": 1,  # Schema version for future compatibility
                "scheduler_type": "sync",
                "policy": self._policy.value,
                "next_pid": self._next_pid,
                "rr_index": self._rr_index,
                "total_steps": self._total_steps,
                "processes": {
                    str(pid): process.serialize()
                    for pid, process in self._processes.items()
                },
            }

    def to_json(self) -> str:
        """
        Serialize the complete scheduler state to a JSON string.

        Returns:
            JSON string with complete scheduler state
        """
        return json.dumps(self.to_dict())

    def load_state(self, data: dict):
        """
        Load scheduler state from a serialized dictionary.

        This replaces the current scheduler state with the deserialized state,
        allowing resumption of all processes exactly where they left off.

        Note: The evaluator instance is preserved; only the process states
        are loaded. The evaluator must be compatible with the serialized state.

        Args:
            data: Serialized scheduler state from to_dict()
        """
        with self._lock:
            # Validate scheduler type
            scheduler_type = data.get("scheduler_type")
            if scheduler_type is not None and scheduler_type != "sync":
                raise ValueError(
                    f"Invalid scheduler type: {scheduler_type} (expected 'sync')"
                )

            # Validate version
            version = data.get("version", 1)
            if version > 1:
                raise ValueError(f"Unsupported serialization version: {version}")

            # Load scheduler metadata
            self._policy = SchedulingPolicy(data["policy"])
            self._next_pid = data["next_pid"]
            self._rr_index = data["rr_index"]
            self._total_steps = data["total_steps"]

            # Load processes
            self._processes.clear()
            for pid_str, process_data in data["processes"].items():
                pid = int(pid_str)
                process = CFOSProcess.deserialize(process_data)
                self._processes[pid] = process

            # Reset runtime state
            self._running = False
            self._stop_requested = False
            self._current_pid = None

            # Wake up any blocking calls
            self._condition.notify_all()

    def load_json(self, json_str: str):
        """
        Load scheduler state from a JSON string.

        Args:
            json_str: JSON string from to_json()
        """
        self.load_state(json.loads(json_str))

    @classmethod
    def from_dict(
        cls, data: dict, evaluator: StacklessCFOSScriptEvaluator
    ) -> "CFOSScheduler":
        """
        Create a new scheduler from serialized state.

        Args:
            data: Serialized scheduler state from to_dict()
            evaluator: The evaluator instance to use

        Returns:
            New CFOSScheduler instance with restored state
        """
        scheduler = cls(evaluator, policy=data["policy"])
        scheduler.load_state(data)
        return scheduler

    @classmethod
    def from_json(
        cls, json_str: str, evaluator: StacklessCFOSScriptEvaluator
    ) -> "CFOSScheduler":
        """
        Create a new scheduler from a JSON string.

        Args:
            json_str: JSON string from to_json()
            evaluator: The evaluator instance to use

        Returns:
            New CFOSScheduler instance with restored state
        """
        return cls.from_dict(json.loads(json_str), evaluator)


class AsyncCFOSScheduler:
    """
    Process scheduler for asynchronous stackless CFOS evaluator.

    Provides the same API as CFOSScheduler but with async methods.
    Thread and coroutine-safe.
    """

    def __init__(
        self,
        evaluator: AsyncStacklessCFOSScriptEvaluator,
        policy: Union[SchedulingPolicy, str] = SchedulingPolicy.ROUND_ROBIN,
    ):
        """
        Initialize the async scheduler.

        Args:
            evaluator: The async stackless evaluator to use
            policy: Scheduling policy
        """
        self._evaluator = evaluator
        if isinstance(policy, str):
            policy = SchedulingPolicy(policy)
        self._policy = policy

        self._processes: Dict[int, CFOSProcess] = {}
        self._next_pid = 1
        self._current_pid: Optional[int] = None
        self._rr_index = 0

        self._lock = asyncio.Lock()
        self._process_available = asyncio.Event()  # For blocking wait
        self._running = False
        self._stop_requested = False

        self._total_steps = 0
        self._scheduler_start_time: Optional[float] = None

    # === Process Submission ===

    def execute(
        self,
        script: str,
        name: str = None,
        priority: int = 0,
        uid: int = 0,
        gid: int = 0,
        max_steps: int = None,
        timeout: float = None,
        env: dict = None,
        signal_handlers: dict = None,
        on_complete: Callable = None,
    ) -> int:
        """
        Submit a CFOS script for execution.

        This method is synchronous for convenience - can be called from anywhere.

        Args:
            script: The CFOS script to execute
            name: Human-readable name for the process
            priority: Nice value (-20 to 19)
            uid: User ID for the process (default 0 = root/system)
            gid: Group ID for the process (default 0 = root/system)
            max_steps: Maximum steps allowed for this process (None = unlimited)
            timeout: Maximum elapsed time in seconds (None = unlimited)
            env: Initial environment variables
            signal_handlers: Dict of signal name -> handler expression
            on_complete: Callback function(result) when process completes

        Returns:
            Process ID (PID)
        """
        # Use a regular lock for the sync execute method
        pid = self._next_pid
        self._next_pid += 1

        if name is None:
            name = f"process-{pid}"

        state = self._evaluator.create_state(script, env)
        priority = max(-20, min(19, priority))

        parsed_handlers = {}
        if signal_handlers:
            for sig, handler in signal_handlers.items():
                if isinstance(handler, str):
                    parsed_handlers[sig] = self._evaluator.parse(handler)
                else:
                    parsed_handlers[sig] = handler

        process = CFOSProcess(
            pid=pid,
            name=name,
            state=state,
            priority=priority,
            uid=uid,
            gid=gid,
            max_steps=max_steps,
            timeout=timeout,
            signal_handlers=parsed_handlers,
            on_complete=on_complete,
        )

        self._processes[pid] = process
        self._process_available.set()  # Wake up any blocking step() calls
        return pid

    # === Scheduling ===

    async def step(self, concurrency: int = 1, block: bool = False) -> int:
        """
        Execute steps on scheduled processes.

        Args:
            concurrency: Number of processes to step in parallel.
                        1 = sequential (default), >1 = parallel execution
            block: If True, block until a process is available to execute.
                   If False (default), return immediately with 0 if no processes.
                   Blocking can be interrupted by calling stop().

        Returns:
            Number of steps executed (0 if no runnable processes and not blocking,
            or if stop was requested while blocking)
        """
        if block:
            while self.get_runnable_count() == 0 and not self._stop_requested:
                self._process_available.clear()
                # Use wait_for with a short timeout to check stop_requested periodically
                try:
                    await asyncio.wait_for(self._process_available.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    continue
            if self._stop_requested:
                return 0

        if concurrency <= 1:
            return await self._step_single()
        else:
            return await self._step_parallel(concurrency)

    async def _step_single(self) -> int:
        """Execute a single step on one process."""
        async with self._lock:
            process = self._select_process()
            if process is None:
                return 0

            self._current_pid = process.pid
            process.status = ProcessStatus.RUNNING

            if process.state.stats.get_start_time() is None:
                process.state.stats._start()

        await self._execute_process_step(process)

        async with self._lock:
            self._current_pid = None

        return 1

    async def _step_parallel(self, concurrency: int) -> int:
        """Execute steps on multiple processes in parallel."""
        async with self._lock:
            processes = self._select_processes(concurrency)
            if not processes:
                return 0

            for process in processes:
                process.status = ProcessStatus.RUNNING
                if process.state.stats.get_start_time() is None:
                    process.state.stats._start()

        # Execute steps in parallel using asyncio.gather
        await asyncio.gather(*[self._execute_process_step(p) for p in processes])

        return len(processes)

    async def _execute_process_step(self, process: CFOSProcess):
        """Execute a single step on a process and update its status."""
        try:
            if process.pending_signals and not process._in_signal_handler:
                await self._handle_signal(process)
            else:
                await self._evaluator.step(process.state)

                if process._in_signal_handler and process.state.done:
                    self._restore_from_signal(process)
        except Exception as e:
            async with self._lock:
                process.status = ProcessStatus.TERMINATED
                process.exit_error = e
                process.state.stats._complete()
            return

        async with self._lock:
            self._total_steps += 1

            # Check if process has exceeded its step limit
            if process.max_steps is not None:
                if process.get_step_count() >= process.max_steps:
                    process.status = ProcessStatus.TERMINATED
                    process.exit_code = None
                    process.exit_error = RuntimeError(
                        f"Process {process.pid} exceeded max_steps limit ({process.max_steps})"
                    )
                    process.state.stats._complete()
                    return

            # Check if process has exceeded its timeout
            if process.timeout is not None:
                elapsed = process.get_stats().get_elapsed_time()
                if elapsed is not None and elapsed >= process.timeout:
                    process.status = ProcessStatus.TERMINATED
                    process.exit_code = None
                    process.exit_error = TimeoutError(
                        f"Process {process.pid} exceeded timeout ({process.timeout}s)"
                    )
                    process.state.stats._complete()
                    return

            if process.state.done and not process._in_signal_handler:
                process.status = ProcessStatus.TERMINATED
                process.exit_code = process.state.result
                process.state.stats._complete()

                if process.on_complete:
                    try:
                        result = process.on_complete(process.exit_code)
                        if hasattr(result, "__await__"):
                            await result
                    except Exception:
                        pass
            else:
                process.status = ProcessStatus.READY

    def _select_processes(self, count: int) -> List[CFOSProcess]:
        """Select multiple processes to run based on scheduling policy."""
        runnable = [
            p
            for p in self._processes.values()
            if p.status in (ProcessStatus.READY, ProcessStatus.RUNNING)
            and not p.state.done
        ]

        if not runnable:
            return []

        count = min(count, len(runnable))

        if self._policy == SchedulingPolicy.ROUND_ROBIN:
            selected = []
            for _ in range(count):
                self._rr_index = self._rr_index % len(runnable)
                selected.append(runnable[self._rr_index])
                self._rr_index += 1
                runnable = [p for p in runnable if p not in selected]
                if not runnable:
                    break
            return selected

        elif self._policy == SchedulingPolicy.PRIORITY:
            sorted_procs = sorted(runnable, key=lambda p: p.priority)
            return sorted_procs[:count]

        elif self._policy == SchedulingPolicy.PRIORITY_RR:
            min_priority = min(p.priority for p in runnable)
            same_priority = [p for p in runnable if p.priority == min_priority]

            if len(same_priority) >= count:
                selected = []
                for _ in range(count):
                    self._rr_index = self._rr_index % len(same_priority)
                    selected.append(same_priority[self._rr_index])
                    self._rr_index += 1
                    same_priority = [p for p in same_priority if p not in selected]
                    if not same_priority:
                        break
                return selected
            else:
                sorted_procs = sorted(runnable, key=lambda p: p.priority)
                return sorted_procs[:count]

        return runnable[:count]

    def _select_process(self) -> Optional[CFOSProcess]:
        """Select next process to run based on scheduling policy."""
        processes = self._select_processes(1)
        return processes[0] if processes else None

    # === Signal Handling ===

    def send_signal(self, pid: int, signal: str) -> bool:
        """Send a signal to a process."""
        if pid not in self._processes:
            return False

        process = self._processes[pid]

        if signal == "SIGKILL":
            self.kill(pid)
            return True

        process.pending_signals.append(signal)
        return True

    async def _handle_signal(self, process: CFOSProcess):
        """Handle a pending signal."""
        signal = process.pending_signals.pop(0)

        if signal not in process.signal_handlers:
            return

        handler_expr = process.signal_handlers[signal]
        process._saved_frame = process.state.stack[-1] if process.state.stack else None
        process._in_signal_handler = True

        handler_env = process.state.global_env.copy()
        handler_env["__signal__"] = signal

        process.state.stack = [EvalFrame(expr=handler_expr, env=handler_env)]
        process.state.done = False

    def _restore_from_signal(self, process: CFOSProcess):
        """Restore process state after signal handler."""
        process._in_signal_handler = False

        if process._saved_frame:
            process.state.stack = [process._saved_frame]
            process.state.done = False
            process._saved_frame = None
        else:
            process.state.done = True

    # === Scheduler Loop ===

    async def run(
        self,
        delay: float = 0.0,
        max_steps: int = None,
        max_time: float = None,
        concurrency: int = 1,
    ) -> Dict[int, Any]:
        """
        Run the scheduler loop until all processes complete.

        Args:
            delay: Delay between steps in seconds
            max_steps: Maximum total steps
            max_time: Maximum time in seconds
            concurrency: Number of processes to step in parallel per iteration.
                        1 = sequential (default), >1 = parallel execution

        Returns:
            Dict mapping PID to result for terminated processes
        """
        async with self._lock:
            self._running = True
            self._stop_requested = False
            self._scheduler_start_time = time.time()

        steps = 0
        try:
            while True:
                async with self._lock:
                    if self._stop_requested:
                        break
                    if not self.has_running_processes():
                        break

                if max_steps and steps >= max_steps:
                    break
                if max_time and (time.time() - self._scheduler_start_time) >= max_time:
                    break

                stepped = await self.step(concurrency)
                if stepped > 0:
                    steps += stepped
                    if delay > 0:
                        await asyncio.sleep(delay)
                else:
                    # No runnable processes - break to avoid busy loop
                    if self.get_runnable_count() == 0:
                        break
                    if delay > 0:
                        await asyncio.sleep(delay)
        finally:
            async with self._lock:
                self._running = False

        return self.get_results()

    def stop(self):
        """Request scheduler loop to stop and wake up any blocking calls."""
        self._stop_requested = True
        self._process_available.set()  # Wake up any blocking step() calls

    def is_running(self) -> bool:
        """Check if scheduler is running."""
        return self._running

    # === Process Control ===

    def pause(self, pid: int) -> bool:
        """Pause a process."""
        if pid not in self._processes:
            return False

        process = self._processes[pid]
        if process.status in (ProcessStatus.TERMINATED, ProcessStatus.KILLED):
            return False

        process.status = ProcessStatus.PAUSED
        return True

    def resume(self, pid: int) -> bool:
        """Resume a paused process."""
        if pid not in self._processes:
            return False

        process = self._processes[pid]
        if process.status != ProcessStatus.PAUSED:
            return False

        process.status = ProcessStatus.READY
        self._process_available.set()  # Wake up any blocking step() calls
        return True

    def kill(self, pid: int) -> bool:
        """Kill a process."""
        if pid not in self._processes:
            return False

        process = self._processes[pid]
        if process.status in (ProcessStatus.TERMINATED, ProcessStatus.KILLED):
            return False

        process.status = ProcessStatus.KILLED
        process.exit_code = None
        process.state.stats._complete()
        return True

    def set_priority(self, pid: int, priority: int) -> bool:
        """Set process priority."""
        if pid not in self._processes:
            return False

        self._processes[pid].priority = max(-20, min(19, priority))
        return True

    def set_max_steps(self, pid: int, max_steps: Optional[int]) -> bool:
        """
        Set maximum steps allowed for a process.

        This can be adjusted while the process is running to dynamically
        change the step limit.

        Args:
            pid: Process ID
            max_steps: Maximum steps allowed (None = unlimited)

        Returns:
            True if set, False if process not found
        """
        if pid not in self._processes:
            return False

        self._processes[pid].max_steps = max_steps
        return True

    def set_timeout(self, pid: int, timeout: Optional[float]) -> bool:
        """
        Set maximum elapsed time allowed for a process.

        This can be adjusted while the process is running to dynamically
        change the timeout.

        Args:
            pid: Process ID
            timeout: Maximum elapsed time in seconds (None = unlimited)

        Returns:
            True if set, False if process not found
        """
        if pid not in self._processes:
            return False

        self._processes[pid].timeout = timeout
        return True

    # === Process Information ===

    def list_processes(self) -> List[dict]:
        """List all processes."""
        return [p.to_dict() for p in self._processes.values()]

    def get_process(self, pid: int) -> Optional[CFOSProcess]:
        """Get process by PID."""
        return self._processes.get(pid)

    def get_process_info(self, pid: int) -> Optional[dict]:
        """Get detailed process information."""
        if pid not in self._processes:
            return None

        process = self._processes[pid]
        info = process.to_dict()
        info["global_env"] = self._safe_serialize(process.get_global_env())
        info["local_env"] = self._safe_serialize(process.get_local_env())
        info["current_expr"] = self._safe_serialize(process.get_current_expr())
        info["signal_handlers"] = list(process.signal_handlers.keys())
        return info

    def get_process_state(self, pid: int) -> Optional[dict]:
        """Get full process state."""
        if pid not in self._processes:
            return None
        return self._processes[pid].state.to_dict()

    def get_result(self, pid: int) -> Any:
        """Get result of terminated process."""
        if pid not in self._processes:
            return None

        process = self._processes[pid]
        if process.status not in (ProcessStatus.TERMINATED, ProcessStatus.KILLED):
            return None

        return process.exit_code

    def get_results(self) -> Dict[int, Any]:
        """Get results of all terminated processes."""
        return {
            pid: p.exit_code
            for pid, p in self._processes.items()
            if p.status == ProcessStatus.TERMINATED
        }

    def has_running_processes(self) -> bool:
        """Check if any non-terminated processes exist."""
        return any(
            p.status not in (ProcessStatus.TERMINATED, ProcessStatus.KILLED)
            for p in self._processes.values()
        )

    def get_runnable_count(self) -> int:
        """Get count of runnable processes."""
        return len(
            [
                p
                for p in self._processes.values()
                if p.status in (ProcessStatus.READY, ProcessStatus.RUNNING)
                and not p.state.done
            ]
        )

    def get_scheduler_stats(self) -> dict:
        """Get scheduler statistics."""
        return {
            "total_steps": self._total_steps,
            "total_processes": len(self._processes),
            "running_processes": self.get_runnable_count(),
            "terminated_processes": len(
                [
                    p
                    for p in self._processes.values()
                    if p.status == ProcessStatus.TERMINATED
                ]
            ),
            "paused_processes": len(
                [
                    p
                    for p in self._processes.values()
                    if p.status == ProcessStatus.PAUSED
                ]
            ),
            "policy": self._policy.value,
            "running": self._running,
        }

    def remove_terminated(self) -> List[int]:
        """Remove terminated processes."""
        to_remove = [
            pid
            for pid, p in self._processes.items()
            if p.status in (ProcessStatus.TERMINATED, ProcessStatus.KILLED)
        ]
        for pid in to_remove:
            del self._processes[pid]
        return to_remove

    def clear(self):
        """Remove all processes."""
        self._processes.clear()
        self._next_pid = 1
        self._rr_index = 0
        self._total_steps = 0

    def _safe_serialize(self, obj) -> Any:
        """Safely serialize an object."""
        if obj is None:
            return None
        if isinstance(obj, (int, float, str, bool)):
            return obj
        if isinstance(obj, Symbol):
            return f"Symbol({obj.value})"
        if isinstance(obj, Closure):
            return f"<Closure params={obj.params}>"
        if isinstance(obj, list):
            return [self._safe_serialize(item) for item in obj[:10]]
        if isinstance(obj, dict):
            return {k: self._safe_serialize(v) for k, v in list(obj.items())[:20]}
        return str(type(obj).__name__)

    # === Serialization ===

    def to_dict(self) -> dict:
        """
        Serialize the entire scheduler state to a dictionary.

        This allows the scheduler to be paused, serialized, transmitted to
        another machine, and resumed with all processes continuing exactly
        where they left off.

        Returns:
            Dictionary containing complete scheduler state including all
            processes and their evaluator states.
        """
        return {
            "version": 1,
            "scheduler_type": "async",
            "policy": self._policy.value,
            "next_pid": self._next_pid,
            "rr_index": self._rr_index,
            "total_steps": self._total_steps,
            "running": self._running,
            "processes": {
                str(pid): process.serialize()
                for pid, process in self._processes.items()
            },
        }

    def to_json(self, indent: int = 2) -> str:
        """
        Serialize the scheduler state to a JSON string.

        Args:
            indent: Number of spaces for JSON indentation (default 2).

        Returns:
            JSON string containing complete scheduler state.
        """
        return json.dumps(self.to_dict(), indent=indent)

    def load_state(self, state: dict) -> None:
        """
        Load scheduler state from a dictionary.

        This replaces the current scheduler state with the deserialized state,
        allowing processes to resume execution where they left off.

        Args:
            state: Dictionary containing serialized scheduler state.

        Raises:
            ValueError: If state format is invalid or incompatible.
        """
        if state.get("scheduler_type") != "async":
            raise ValueError(
                f"Invalid scheduler type: {state.get('scheduler_type')} "
                f"(expected 'async')"
            )

        version = state.get("version", 0)
        if version > 1:
            raise ValueError(f"Unsupported serialization version: {version}")

        # Load scheduler metadata
        self._policy = SchedulingPolicy(state["policy"])
        self._next_pid = state["next_pid"]
        self._rr_index = state["rr_index"]
        self._total_steps = state["total_steps"]
        self._running = state.get("running", False)

        # Clear existing processes and load serialized ones
        self._processes.clear()
        for pid_str, process_data in state.get("processes", {}).items():
            pid = int(pid_str)
            process = CFOSProcess.deserialize(process_data)
            self._processes[pid] = process

    def load_json(self, json_str: str) -> None:
        """
        Load scheduler state from a JSON string.

        Args:
            json_str: JSON string containing serialized scheduler state.
        """
        self.load_state(json.loads(json_str))

    @classmethod
    def from_dict(cls, state: dict, **kwargs) -> "AsyncCFOSScheduler":
        """
        Create a new async scheduler from a serialized state dictionary.

        Args:
            state: Dictionary containing serialized scheduler state.
            **kwargs: Additional arguments passed to scheduler constructor.

        Returns:
            New AsyncCFOSScheduler instance with restored state.
        """
        scheduler = cls(**kwargs)
        scheduler.load_state(state)
        return scheduler

    @classmethod
    def from_json(cls, json_str: str, **kwargs) -> "AsyncCFOSScheduler":
        """
        Create a new async scheduler from a JSON string.

        Args:
            json_str: JSON string containing serialized scheduler state.
            **kwargs: Additional arguments passed to scheduler constructor.

        Returns:
            New AsyncCFOSScheduler instance with restored state.
        """
        return cls.from_dict(json.loads(json_str), **kwargs)
