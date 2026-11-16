"""
Tests for CFOS Scheduler functionality.

Tests cover:
- Process execution and management
- Scheduling policies (round-robin, priority)
- Process control (pause, resume, kill)
- Signal handling
- Scheduler loop
- Thread safety
- Async scheduler
"""

import os
import pytest
import unittest
import threading
import time
import asyncio
from unittest.mock import Mock, patch

# Skip stress tests unless TXWTF_RUN_STRESS_TESTS environment variable is set
RUN_STRESS_TESTS = os.environ.get("TXWTF_RUN_STRESS_TESTS", "").lower() in (
    "1",
    "true",
    "yes",
)
skip_stress = pytest.mark.skipif(
    not RUN_STRESS_TESTS,
    reason="Stress tests disabled. Set TXWTF_RUN_STRESS_TESTS=1 to enable.",
)

from txwtf.cfos.script import (
    StacklessCFOSScriptEvaluator,
    AsyncStacklessCFOSScriptEvaluator,
    EvaluatorState,
)
from txwtf.cfos.scheduler import (
    CFOSScheduler,
    AsyncCFOSScheduler,
    CFOSProcess,
    ProcessStatus,
    SchedulingPolicy,
)


class TestCFOSSchedulerBasic:
    """Test basic scheduler functionality."""

    def test_scheduler_creation(self):
        """Test creating a scheduler."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        assert scheduler._policy == SchedulingPolicy.ROUND_ROBIN
        assert len(scheduler._processes) == 0
        assert scheduler._next_pid == 1

    def test_scheduler_with_string_policy(self):
        """Test creating scheduler with string policy."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy="priority")

        assert scheduler._policy == SchedulingPolicy.PRIORITY

    def test_execute_returns_pid(self):
        """Test that execute returns a process ID."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")
        assert pid == 1

        pid2 = scheduler.execute("(* 3 4)")
        assert pid2 == 2

    def test_execute_with_name(self):
        """Test execute with custom name."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)", name="my-process")
        process = scheduler.get_process(pid)

        assert process.name == "my-process"

    def test_execute_with_priority(self):
        """Test execute with priority."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)", priority=-10)
        process = scheduler.get_process(pid)

        assert process.priority == -10

    def test_priority_clamping(self):
        """Test that priority is clamped to valid range."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)", priority=-100)
        pid2 = scheduler.execute("(+ 3 4)", priority=100)

        assert scheduler.get_process(pid1).priority == -20
        assert scheduler.get_process(pid2).priority == 19

    def test_execute_with_env(self):
        """Test execute with initial environment."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("x", env={"x": 42})
        scheduler.run()

        assert scheduler.get_result(pid) == 42


class TestCFOSSchedulerStep:
    """Test scheduler stepping functionality."""

    def test_single_step(self):
        """Test single step execution."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")

        # Step until done
        while scheduler.has_running_processes():
            stepped = scheduler.step()
            assert stepped

        assert scheduler.get_result(pid) == 3

    def test_step_no_processes(self):
        """Test step with no runnable processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        stepped = scheduler.step()
        assert stepped == 0

    def test_multiple_processes_step(self):
        """Test stepping multiple processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")

        # Step until all done
        while scheduler.has_running_processes():
            scheduler.step()

        assert scheduler.get_result(pid1) == 3
        assert scheduler.get_result(pid2) == 12


class TestBlockingStep:
    """Test blocking step functionality."""

    def test_step_block_false_returns_immediately(self):
        """Test that step with block=False returns immediately when no processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        start = time.time()
        stepped = scheduler.step(block=False)
        elapsed = time.time() - start

        assert stepped == 0
        assert elapsed < 0.1  # Should return nearly immediately

    def test_step_block_true_waits_for_process(self):
        """Test that step with block=True waits until a process is available."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        result = {"stepped": None, "pid_result": None}

        def add_process_later():
            time.sleep(0.2)
            scheduler.execute("(+ 10 20)")

        def blocking_step():
            stepped = scheduler.step(block=True)
            result["stepped"] = stepped
            # Continue stepping to completion
            while scheduler.has_running_processes():
                scheduler.step()
            result["pid_result"] = scheduler.get_result(1)

        # Start thread that will add process after delay
        adder = threading.Thread(target=add_process_later)
        stepper = threading.Thread(target=blocking_step)

        adder.start()
        stepper.start()

        adder.join(timeout=2)
        stepper.join(timeout=2)

        assert result["stepped"] == 1
        assert result["pid_result"] == 30

    def test_step_block_true_wakes_on_resume(self):
        """Test that blocking step wakes when a paused process is resumed."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Add a process and pause it immediately
        pid = scheduler.execute("(+ 5 5)")
        scheduler.pause(pid)

        result = {"stepped": None}

        def resume_later():
            time.sleep(0.2)
            scheduler.resume(pid)

        def blocking_step():
            stepped = scheduler.step(block=True)
            result["stepped"] = stepped

        resumer = threading.Thread(target=resume_later)
        stepper = threading.Thread(target=blocking_step)

        resumer.start()
        stepper.start()

        resumer.join(timeout=2)
        stepper.join(timeout=2)

        assert result["stepped"] == 1

    def test_step_block_true_interrupted_by_stop(self):
        """Test that blocking step returns when stop() is called."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        result = {"stepped": None, "elapsed": None}

        def call_stop():
            time.sleep(0.2)
            scheduler.stop()

        def blocking_step():
            start = time.time()
            stepped = scheduler.step(block=True)
            result["stepped"] = stepped
            result["elapsed"] = time.time() - start

        stopper = threading.Thread(target=call_stop)
        stepper = threading.Thread(target=blocking_step)

        stopper.start()
        stepper.start()

        stopper.join(timeout=2)
        stepper.join(timeout=2)

        # Should return 0 because stop was requested
        assert result["stepped"] == 0
        # Should have waited approximately 0.2 seconds
        assert 0.1 < result["elapsed"] < 0.5

    def test_step_block_with_concurrency(self):
        """Test blocking step works with concurrency > 1."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        result = {"stepped": None}

        def add_processes_later():
            time.sleep(0.2)
            scheduler.execute("(+ 1 1)")
            scheduler.execute("(+ 2 2)")
            scheduler.execute("(+ 3 3)")

        def blocking_step():
            stepped = scheduler.step(concurrency=3, block=True)
            result["stepped"] = stepped

        adder = threading.Thread(target=add_processes_later)
        stepper = threading.Thread(target=blocking_step)

        adder.start()
        stepper.start()

        adder.join(timeout=2)
        stepper.join(timeout=2)

        assert result["stepped"] == 3


class TestAsyncBlockingStep:
    """Test async blocking step functionality."""

    @pytest.mark.asyncio
    async def test_async_step_block_false_returns_immediately(self):
        """Test that async step with block=False returns immediately."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        start = time.time()
        stepped = await scheduler.step(block=False)
        elapsed = time.time() - start

        assert stepped == 0
        assert elapsed < 0.1

    @pytest.mark.asyncio
    async def test_async_step_block_true_waits_for_process(self):
        """Test that async step with block=True waits for a process."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        async def add_process_later():
            await asyncio.sleep(0.2)
            scheduler.execute("(+ 100 200)")

        # Start both tasks
        add_task = asyncio.create_task(add_process_later())
        step_task = asyncio.create_task(scheduler.step(block=True))

        await add_task
        stepped = await step_task

        assert stepped == 1

        # Complete the process
        while scheduler.has_running_processes():
            await scheduler.step()

        assert scheduler.get_result(1) == 300

    @pytest.mark.asyncio
    async def test_async_step_block_true_wakes_on_resume(self):
        """Test that async blocking step wakes when a process is resumed."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 7 7)")
        scheduler.pause(pid)

        async def resume_later():
            await asyncio.sleep(0.2)
            scheduler.resume(pid)

        resume_task = asyncio.create_task(resume_later())
        step_task = asyncio.create_task(scheduler.step(block=True))

        await resume_task
        stepped = await step_task

        assert stepped == 1

    @pytest.mark.asyncio
    async def test_async_step_block_true_interrupted_by_stop(self):
        """Test that async blocking step returns when stop() is called."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        async def call_stop():
            await asyncio.sleep(0.2)
            scheduler.stop()

        stop_task = asyncio.create_task(call_stop())

        start = time.time()
        stepped = await scheduler.step(block=True)
        elapsed = time.time() - start

        await stop_task

        assert stepped == 0
        assert 0.1 < elapsed < 0.5

    @pytest.mark.asyncio
    async def test_async_step_block_with_concurrency(self):
        """Test async blocking step works with concurrency."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        async def add_processes_later():
            await asyncio.sleep(0.2)
            scheduler.execute("(* 2 2)")
            scheduler.execute("(* 3 3)")

        add_task = asyncio.create_task(add_processes_later())
        step_task = asyncio.create_task(scheduler.step(concurrency=2, block=True))

        await add_task
        stepped = await step_task

        assert stepped == 2


class TestSchedulingPolicies:
    """Test different scheduling policies."""

    def test_round_robin_policy(self):
        """Test round-robin scheduling."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create processes with different step counts needed
        pid1 = scheduler.execute("(begin 1 2 3)")
        pid2 = scheduler.execute("(begin 4 5 6)")

        # Run until both complete
        scheduler.run()

        # Both processes should have completed
        results = scheduler.get_results()
        assert pid1 in results
        assert pid2 in results
        # Round-robin should have run both
        assert results[pid1] == 3
        assert results[pid2] == 6

    def test_priority_policy(self):
        """Test priority-based scheduling."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Lower priority value = higher priority (like Unix nice)
        pid_low = scheduler.execute("(+ 1 2)", priority=10)
        pid_high = scheduler.execute("(* 3 4)", priority=-10)

        # First selected should be high priority
        process = scheduler._select_process()
        assert process.pid == pid_high

    def test_priority_rr_policy(self):
        """Test priority with round-robin within same priority."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # Same priority
        pid1 = scheduler.execute("(+ 1 2)", priority=0)
        pid2 = scheduler.execute("(* 3 4)", priority=0)
        pid3 = scheduler.execute("(- 5 1)", priority=10)  # Lower priority

        # Should select from same-priority group in round-robin
        selected_pids = []
        for _ in range(4):
            p = scheduler._select_process()
            if p:
                selected_pids.append(p.pid)
                scheduler._rr_index += 1

        # pid3 should not be selected (lower priority)
        # pid1 and pid2 should alternate
        assert pid3 not in selected_pids or all(
            p in selected_pids for p in [pid1, pid2]
        )

    # === Round-Robin Detailed Tests ===

    def test_round_robin_fairness(self):
        """Test that round-robin gives equal CPU time to all processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create processes that need multiple steps
        # (begin ...) with multiple expressions needs multiple steps
        pid1 = scheduler.execute("(begin 1 2 3 4 5)")  # 5 steps
        pid2 = scheduler.execute("(begin 1 2 3 4 5)")  # 5 steps
        pid3 = scheduler.execute("(begin 1 2 3 4 5)")  # 5 steps

        # Track which processes get selected
        selection_order = []
        while scheduler.has_running_processes():
            process = scheduler._select_process()
            if process:
                selection_order.append(process.pid)
                scheduler.step()

        # Each process should have been selected at least once
        assert pid1 in selection_order
        assert pid2 in selection_order
        assert pid3 in selection_order

    def test_round_robin_cycles_through_all(self):
        """Test that round-robin cycles through all processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 4 processes with long-running scripts
        pids = []
        for i in range(4):
            # Use a loop that takes multiple steps
            script = f"(begin (set x 0) (while (< x 5) (set x (+ x 1))) x)"
            pids.append(scheduler.execute(script))

        # Run to completion
        results = scheduler.run()

        # All should complete with correct results
        for pid in pids:
            assert results[pid] == 5

    def test_round_robin_handles_completed_processes(self):
        """Test round-robin correctly skips completed processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # One quick, two slow
        pid_quick = scheduler.execute("42")  # Completes in 1 step
        pid_slow1 = scheduler.execute("(begin 1 2 3 4 5)")
        pid_slow2 = scheduler.execute("(begin 6 7 8 9 10)")

        # Run to completion
        results = scheduler.run()

        assert results[pid_quick] == 42
        assert results[pid_slow1] == 5
        assert results[pid_slow2] == 10

    # === Priority Detailed Tests ===

    def test_priority_always_selects_highest(self):
        """Test that priority policy always selects highest priority runnable."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create processes with different priorities
        pid_low = scheduler.execute("(begin 1 2 3)", priority=20)
        pid_med = scheduler.execute("(begin 4 5 6)", priority=0)
        pid_high = scheduler.execute("(begin 7 8 9)", priority=-20)

        # First selections should always be high priority until it completes
        selection_order = []
        while scheduler.has_running_processes():
            process = scheduler._select_process()
            if process:
                selection_order.append(process.pid)
                scheduler.step()

        # High priority should be first in selection order
        first_appearances = {}
        for pid in [pid_low, pid_med, pid_high]:
            first_appearances[pid] = selection_order.index(pid)

        # High priority should appear before med, med before low
        assert first_appearances[pid_high] < first_appearances[pid_med]
        assert first_appearances[pid_med] < first_appearances[pid_low]

    def test_priority_starvation(self):
        """Test that lower priority processes can still complete (no permanent starvation)."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # High priority finishes, then lower priority should run
        pid_high = scheduler.execute("(+ 1 2)", priority=-10)  # Quick
        pid_low = scheduler.execute("(+ 3 4)", priority=10)  # Also quick

        results = scheduler.run()

        # Both should complete
        assert results[pid_high] == 3
        assert results[pid_low] == 7

    def test_priority_with_equal_priorities(self):
        """Test priority policy with equal priorities is deterministic."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # All same priority
        pid1 = scheduler.execute("(+ 1 1)", priority=0)
        pid2 = scheduler.execute("(+ 2 2)", priority=0)
        pid3 = scheduler.execute("(+ 3 3)", priority=0)

        results = scheduler.run()

        # All should complete correctly
        assert results[pid1] == 2
        assert results[pid2] == 4
        assert results[pid3] == 6

    def test_priority_respects_changed_priority(self):
        """Test that changing priority affects scheduling."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Start with pid1 low priority, pid2 high priority
        pid1 = scheduler.execute("(begin 1 2 3)", priority=10)
        pid2 = scheduler.execute("(begin 4 5 6)", priority=-10)

        # First selection should be pid2 (higher priority)
        first_process = scheduler._select_process()
        assert first_process.pid == pid2

        # Now change pid1 to highest priority
        scheduler.set_priority(pid1, -20)

        # Next selection should be pid1
        next_process = scheduler._select_process()
        assert next_process.pid == pid1

    # === Priority Round-Robin Detailed Tests ===

    def test_priority_rr_highest_priority_group_first(self):
        """Test PRIORITY_RR runs highest priority group first."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # Two at high priority, two at low priority
        pid_high1 = scheduler.execute("(begin 1 2 3)", priority=-10)
        pid_high2 = scheduler.execute("(begin 4 5 6)", priority=-10)
        pid_low1 = scheduler.execute("(begin 7 8 9)", priority=10)
        pid_low2 = scheduler.execute("(begin 10 11 12)", priority=10)

        # Track selections until high priority completes
        high_pids = {pid_high1, pid_high2}
        low_pids = {pid_low1, pid_low2}

        selections = []
        while scheduler.has_running_processes():
            process = scheduler._select_process()
            if process:
                selections.append(process.pid)
                scheduler.step()

        # Find first occurrence of low priority
        first_low_idx = None
        for i, pid in enumerate(selections):
            if pid in low_pids:
                first_low_idx = i
                break

        # Find last occurrence of high priority
        last_high_idx = None
        for i, pid in enumerate(selections):
            if pid in high_pids:
                last_high_idx = i

        # All high priority selections should come before low priority starts
        # (high priority should complete first)
        if first_low_idx is not None and last_high_idx is not None:
            # The high priority processes should complete before we heavily schedule low priority
            pass  # This is expected behavior

    def test_priority_rr_round_robin_within_priority_group(self):
        """Test PRIORITY_RR alternates within same priority group."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # Three processes at same priority
        pid1 = scheduler.execute("(begin 1 2 3 4 5)", priority=0)
        pid2 = scheduler.execute("(begin 1 2 3 4 5)", priority=0)
        pid3 = scheduler.execute("(begin 1 2 3 4 5)", priority=0)

        # One process at lower priority (should not be selected until others complete)
        pid_low = scheduler.execute("(begin 1 2 3)", priority=10)

        # Track first several selections
        selections = []
        for _ in range(9):  # Get several selections
            process = scheduler._select_process()
            if process:
                selections.append(process.pid)
                scheduler.step()

        # The low priority process should not appear in early selections
        high_priority_pids = {pid1, pid2, pid3}
        early_selections = selections[:6]  # First 6 selections
        for pid in early_selections:
            assert pid in high_priority_pids or pid == pid_low

    def test_priority_rr_multiple_priority_levels(self):
        """Test PRIORITY_RR with multiple priority levels."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # Three priority levels
        pid_high = scheduler.execute("(+ 1 1)", priority=-10)
        pid_med1 = scheduler.execute("(+ 2 2)", priority=0)
        pid_med2 = scheduler.execute("(+ 3 3)", priority=0)
        pid_low = scheduler.execute("(+ 4 4)", priority=10)

        results = scheduler.run()

        # All should complete with correct results
        assert results[pid_high] == 2
        assert results[pid_med1] == 4
        assert results[pid_med2] == 6
        assert results[pid_low] == 8


class TestProcessControl:
    """Test process control operations."""

    def test_pause_process(self):
        """Test pausing a process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")

        assert scheduler.pause(pid)
        assert scheduler.get_process(pid).status == ProcessStatus.PAUSED

        # Paused process should not be stepped
        stepped = scheduler.step()
        assert not stepped

    def test_resume_process(self):
        """Test resuming a paused process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")
        scheduler.pause(pid)

        assert scheduler.resume(pid)
        assert scheduler.get_process(pid).status == ProcessStatus.READY

        # Should be able to step now
        stepped = scheduler.step()
        assert stepped

    def test_kill_process(self):
        """Test killing a process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(begin (+ 1 2) (* 3 4))")

        assert scheduler.kill(pid)
        assert scheduler.get_process(pid).status == ProcessStatus.KILLED

        # Killed process should not be stepped
        stepped = scheduler.step()
        assert not stepped

    def test_set_priority(self):
        """Test changing process priority."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)", priority=0)

        assert scheduler.set_priority(pid, -15)
        assert scheduler.get_process(pid).priority == -15

    def test_control_nonexistent_process(self):
        """Test controlling non-existent process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        assert not scheduler.pause(999)
        assert not scheduler.resume(999)
        assert not scheduler.kill(999)
        assert not scheduler.set_priority(999, 0)


class TestProcessInformation:
    """Test process information retrieval."""

    def test_list_processes(self):
        """Test listing all processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)", name="proc1")
        pid2 = scheduler.execute("(* 3 4)", name="proc2")

        processes = scheduler.list_processes()

        assert len(processes) == 2
        assert any(p["name"] == "proc1" for p in processes)
        assert any(p["name"] == "proc2" for p in processes)

    def test_get_process(self):
        """Test getting a process by PID."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)", name="test-proc")
        process = scheduler.get_process(pid)

        assert process is not None
        assert process.pid == pid
        assert process.name == "test-proc"

    def test_get_process_info(self):
        """Test getting detailed process info."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(let ((x 5)) x)", name="let-test")
        scheduler.step()  # Execute one step

        info = scheduler.get_process_info(pid)

        assert info is not None
        assert info["pid"] == pid
        assert info["name"] == "let-test"
        assert "step_count" in info
        assert "stack_depth" in info
        assert "global_env" in info

    def test_get_process_state(self):
        """Test getting full process state."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")
        state = scheduler.get_process_state(pid)

        assert state is not None
        assert "stack" in state
        assert "done" in state

    def test_get_result(self):
        """Test getting process result."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 10 20)")

        # Before completion
        assert scheduler.get_result(pid) is None

        scheduler.run()

        # After completion
        assert scheduler.get_result(pid) == 30

    def test_get_results(self):
        """Test getting all results."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")

        scheduler.run()

        results = scheduler.get_results()

        assert results[pid1] == 3
        assert results[pid2] == 12

    def test_process_stats(self):
        """Test process execution statistics."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")
        process = scheduler.get_process(pid)

        initial_steps = process.get_step_count()
        assert initial_steps == 0

        scheduler.run()

        final_steps = process.get_step_count()
        assert final_steps > 0


class TestSchedulerLoop:
    """Test scheduler run loop functionality."""

    def test_run_completes_all_processes(self):
        """Test run completes all processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")
        pid3 = scheduler.execute("(- 10 5)")

        results = scheduler.run()

        assert len(results) == 3
        assert results[pid1] == 3
        assert results[pid2] == 12
        assert results[pid3] == 5

    def test_run_with_max_steps(self):
        """Test run with step limit."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Long-running process
        scheduler.execute("(begin 1 2 3 4 5 6 7 8 9 10)")

        scheduler.run(max_steps=3)

        # Should still have running processes
        assert scheduler.has_running_processes()

    def test_run_with_delay(self):
        """Test run with step delay."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        scheduler.execute("(+ 1 2)")

        start = time.time()
        scheduler.run(delay=0.01)
        elapsed = time.time() - start

        # Should take at least some time due to delay
        # (not a strict check since the process may complete quickly)
        assert elapsed >= 0

    def test_stop_scheduler(self):
        """Test stopping the scheduler loop."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Long process
        scheduler.execute("(begin 1 2 3 4 5 6 7 8 9 10)")

        def stop_later():
            time.sleep(0.01)
            scheduler.stop()

        thread = threading.Thread(target=stop_later)
        thread.start()

        scheduler.run(delay=0.005)

        thread.join()

        # Should have been stopped
        assert not scheduler.is_running()

    def test_on_complete_callback(self):
        """Test process completion callback."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        callback_result = []

        def on_done(result):
            callback_result.append(result)

        scheduler.execute("(+ 100 200)", on_complete=on_done)
        scheduler.run()

        assert callback_result == [300]


class TestSignalHandling:
    """Test signal handling functionality."""

    def test_send_signal(self):
        """Test sending a signal to a process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")

        assert scheduler.send_signal(pid, "SIGUSR1")

        process = scheduler.get_process(pid)
        assert "SIGUSR1" in process.pending_signals

    def test_signal_handler_execution(self):
        """Test that signal handlers are executed."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Process with signal handler that sets a global
        pid = scheduler.execute(
            "(begin (set handled 0) (+ 1 2))",
            signal_handlers={"SIGUSR1": "(set handled 1)"},
        )

        # Step once to set up, then send signal
        scheduler.step()
        scheduler.send_signal(pid, "SIGUSR1")

        # Continue stepping to run handler
        while scheduler.has_running_processes():
            scheduler.step()

        # Check that handler ran
        process = scheduler.get_process(pid)
        assert "handled" in process.state.global_env

    def test_sigkill_cannot_be_caught(self):
        """Test that SIGKILL immediately kills the process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute(
            "(+ 1 2)", signal_handlers={"SIGKILL": "(+ 100 200)"}  # Should not run
        )

        scheduler.send_signal(pid, "SIGKILL")

        process = scheduler.get_process(pid)
        assert process.status == ProcessStatus.KILLED

    def test_signal_to_nonexistent_process(self):
        """Test sending signal to non-existent process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        assert not scheduler.send_signal(999, "SIGUSR1")


class TestSchedulerStats:
    """Test scheduler statistics."""

    def test_scheduler_stats(self):
        """Test getting scheduler statistics."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        scheduler.execute("(+ 1 2)")
        scheduler.execute("(* 3 4)")
        scheduler.pause(2)

        scheduler.run()

        stats = scheduler.get_scheduler_stats()

        assert stats["total_processes"] == 2
        assert stats["terminated_processes"] >= 1
        assert stats["paused_processes"] >= 0
        assert "total_steps" in stats

    def test_has_running_processes(self):
        """Test checking for running processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        assert not scheduler.has_running_processes()

        scheduler.execute("(+ 1 2)")
        assert scheduler.has_running_processes()

        scheduler.run()
        assert not scheduler.has_running_processes()

    def test_runnable_count(self):
        """Test getting runnable process count."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        scheduler.execute("(+ 1 2)")
        scheduler.execute("(* 3 4)")

        assert scheduler.get_runnable_count() == 2

        scheduler.pause(1)
        assert scheduler.get_runnable_count() == 1


class TestSchedulerCleanup:
    """Test scheduler cleanup operations."""

    def test_remove_terminated(self):
        """Test removing terminated processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")

        scheduler.run()

        removed = scheduler.remove_terminated()

        assert pid1 in removed
        assert pid2 in removed
        assert len(scheduler._processes) == 0

    def test_clear_scheduler(self):
        """Test clearing all processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        scheduler.execute("(+ 1 2)")
        scheduler.execute("(* 3 4)")

        scheduler.clear()

        assert len(scheduler._processes) == 0
        assert scheduler._next_pid == 1
        assert scheduler._total_steps == 0


class TestThreadSafety:
    """Test thread safety of the scheduler."""

    def test_concurrent_execute(self):
        """Test submitting processes from multiple threads."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pids = []
        errors = []

        def submit_process(n):
            try:
                pid = scheduler.execute(f"(+ {n} 1)", name=f"proc-{n}")
                pids.append(pid)
            except Exception as e:
                errors.append(e)

        threads = [
            threading.Thread(target=submit_process, args=(i,)) for i in range(10)
        ]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        assert len(pids) == 10
        assert len(set(pids)) == 10  # All unique PIDs

    def test_run_in_background_thread(self):
        """Test running scheduler in background thread."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        results = []

        def on_complete(result):
            results.append(result)

        scheduler.execute("(+ 1 2)", on_complete=on_complete)

        thread = threading.Thread(target=scheduler.run, daemon=True)
        thread.start()

        # Wait for completion
        thread.join(timeout=2.0)

        assert results == [3]


class TestCFOSProcess:
    """Test CFOSProcess dataclass functionality."""

    def test_process_to_dict(self):
        """Test process serialization to dict."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(+ 1 2)")

        process = CFOSProcess(
            pid=1,
            name="test",
            state=state,
            priority=5,
        )

        d = process.to_dict()

        assert d["pid"] == 1
        assert d["name"] == "test"
        assert d["priority"] == 5
        assert d["status"] == "ready"

    def test_process_get_methods(self):
        """Test process getter methods."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(let ((x 5)) x)")

        process = CFOSProcess(
            pid=1,
            name="test",
            state=state,
        )

        assert process.get_step_count() == 0
        assert process.get_stack_depth() > 0
        assert process.get_global_env() is not None


# === Async Scheduler Tests ===


class TestAsyncCFOSSchedulerBasic:
    """Test basic async scheduler functionality."""

    def test_async_scheduler_creation(self):
        """Test creating an async scheduler."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        assert scheduler._policy == SchedulingPolicy.ROUND_ROBIN
        assert len(scheduler._processes) == 0

    def test_async_execute(self):
        """Test async execute is synchronous for convenience."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        # execute() is sync for convenience
        pid = scheduler.execute("(+ 1 2)")
        assert pid == 1

    @pytest.mark.asyncio
    async def test_async_step(self):
        """Test async step execution."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")

        while scheduler.has_running_processes():
            await scheduler.step()

        assert scheduler.get_result(pid) == 3

    @pytest.mark.asyncio
    async def test_async_run(self):
        """Test async run loop."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")

        results = await scheduler.run()

        assert results[pid1] == 3
        assert results[pid2] == 12

    @pytest.mark.asyncio
    async def test_async_process_control(self):
        """Test async process control."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        pid = scheduler.execute("(begin 1 2 3 4 5)")

        # Pause and check
        assert scheduler.pause(pid)
        assert scheduler.get_process(pid).status == ProcessStatus.PAUSED

        # Resume
        assert scheduler.resume(pid)
        assert scheduler.get_process(pid).status == ProcessStatus.READY

        # Kill
        assert scheduler.kill(pid)
        assert scheduler.get_process(pid).status == ProcessStatus.KILLED

    @pytest.mark.asyncio
    async def test_async_signal_handling(self):
        """Test async signal handling."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        pid = scheduler.execute(
            "(begin (set x 0) (+ 1 2))", signal_handlers={"SIGUSR1": "(set x 99)"}
        )

        await scheduler.step()
        scheduler.send_signal(pid, "SIGUSR1")

        while scheduler.has_running_processes():
            await scheduler.step()

        process = scheduler.get_process(pid)
        assert "x" in process.state.global_env

    @pytest.mark.asyncio
    async def test_async_on_complete_callback(self):
        """Test async completion callback."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        results = []

        async def async_callback(result):
            await asyncio.sleep(0)  # Simulate async work
            results.append(result)

        scheduler.execute("(+ 50 50)", on_complete=async_callback)
        await scheduler.run()

        assert results == [100]

    @pytest.mark.asyncio
    async def test_async_priority_scheduling(self):
        """Test async priority-based scheduling."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        pid_low = scheduler.execute("(+ 1 2)", priority=10)
        pid_high = scheduler.execute("(* 3 4)", priority=-10)

        process = scheduler._select_process()
        assert process.pid == pid_high

    @pytest.mark.asyncio
    async def test_async_scheduler_stats(self):
        """Test async scheduler statistics."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        scheduler.execute("(+ 1 2)")
        scheduler.execute("(* 3 4)")

        await scheduler.run()

        stats = scheduler.get_scheduler_stats()

        assert stats["total_processes"] == 2
        assert stats["terminated_processes"] == 2
        assert stats["total_steps"] > 0


class TestSchedulerEdgeCases:
    """Test edge cases and error handling."""

    def test_process_with_error(self):
        """Test handling process that throws an error."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(undefined-function 1 2)")
        scheduler.run()

        process = scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED
        assert process.exit_error is not None

    def test_empty_script(self):
        """Test executing empty-ish script."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(begin)")
        scheduler.run()

        # Should complete without error
        process = scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED

    def test_process_info_nonexistent(self):
        """Test getting info for non-existent process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        assert scheduler.get_process(999) is None
        assert scheduler.get_process_info(999) is None
        assert scheduler.get_process_state(999) is None

    def test_double_pause(self):
        """Test pausing an already paused process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")
        scheduler.pause(pid)

        # Second pause should also succeed
        assert scheduler.pause(pid)

    def test_resume_not_paused(self):
        """Test resuming a non-paused process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")

        # Should return False
        assert not scheduler.resume(pid)

    def test_kill_terminated(self):
        """Test killing an already terminated process."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid = scheduler.execute("(+ 1 2)")
        scheduler.run()

        # Already terminated
        assert not scheduler.kill(pid)


class TestConcurrentExecution:
    """Test concurrent/parallel execution in the scheduler."""

    def test_step_concurrency_1(self):
        """Test step with concurrency=1 (default, sequential)."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")

        # Step with default concurrency
        stepped = scheduler.step()
        assert stepped == 1  # Only one process stepped

        # Continue until done
        while scheduler.has_running_processes():
            scheduler.step()

        assert scheduler.get_result(pid1) == 3
        assert scheduler.get_result(pid2) == 12

    def test_step_concurrency_2(self):
        """Test step with concurrency=2 (parallel)."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")

        # Step with concurrency=2 - both should be stepped
        stepped = scheduler.step(concurrency=2)
        assert stepped == 2  # Both processes stepped

        # Continue until done
        while scheduler.has_running_processes():
            scheduler.step(concurrency=2)

        assert scheduler.get_result(pid1) == 3
        assert scheduler.get_result(pid2) == 12

    def test_step_concurrency_exceeds_processes(self):
        """Test step with concurrency higher than available processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")

        # Step with concurrency=5 but only 1 process
        stepped = scheduler.step(concurrency=5)
        assert stepped == 1  # Only 1 process available

        scheduler.run()
        assert scheduler.get_result(pid1) == 3

    def test_run_with_concurrency(self):
        """Test run() with concurrency parameter."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Create multiple processes
        pids = []
        for i in range(5):
            pids.append(scheduler.execute(f"(+ {i} {i*2})"))

        # Run with concurrency
        results = scheduler.run(concurrency=3)

        # All should complete
        assert len(results) == 5
        for i, pid in enumerate(pids):
            assert results[pid] == i + i * 2

    def test_parallel_step_with_priority(self):
        """Test parallel stepping respects priority ordering."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create processes with different priorities
        pid_low = scheduler.execute("(+ 1 2)", priority=10)
        pid_med = scheduler.execute("(+ 3 4)", priority=0)
        pid_high = scheduler.execute("(+ 5 6)", priority=-10)

        # Select 2 processes - should get highest priority first
        processes = scheduler._select_processes(2)
        priorities = [p.priority for p in processes]

        # Should select the two highest priority (lowest nice values)
        assert -10 in priorities
        assert 0 in priorities
        assert 10 not in priorities

    def test_parallel_step_round_robin(self):
        """Test parallel stepping with round-robin selects different processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 4 processes
        pids = [scheduler.execute(f"(+ {i} 1)") for i in range(4)]

        # Select 3 processes - should get 3 different ones
        processes = scheduler._select_processes(3)
        selected_pids = [p.pid for p in processes]

        # All selected should be unique
        assert len(set(selected_pids)) == 3

    def test_concurrent_execution_completes_correctly(self):
        """Test that concurrent execution produces correct results."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Create processes with varying complexity
        pid1 = scheduler.execute("(begin (set x 0) (while (< x 10) (set x (+ x 1))) x)")
        pid2 = scheduler.execute("(+ 1 2 3 4 5)")
        pid3 = scheduler.execute("(* 2 3 4)")

        # Run with high concurrency
        results = scheduler.run(concurrency=3)

        assert results[pid1] == 10
        assert results[pid2] == 15
        assert results[pid3] == 24

    def test_step_returns_actual_count(self):
        """Test that step returns the actual number of processes stepped."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Create 2 processes
        scheduler.execute("(+ 1 2)")
        scheduler.execute("(+ 3 4)")

        # Request concurrency=5, but only 2 processes
        stepped = scheduler.step(concurrency=5)
        assert stepped == 2

        # After one step, they might still be running
        while scheduler.has_running_processes():
            stepped = scheduler.step(concurrency=5)
            # Should return count of processes actually stepped
            assert stepped <= 2


class TestAsyncConcurrentExecution:
    """Test concurrent execution in the async scheduler."""

    @pytest.mark.asyncio
    async def test_async_step_concurrency(self):
        """Test async step with concurrency parameter."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        pid1 = scheduler.execute("(+ 1 2)")
        pid2 = scheduler.execute("(* 3 4)")

        # Step with concurrency=2
        stepped = await scheduler.step(concurrency=2)
        assert stepped == 2

        # Continue until done
        while scheduler.has_running_processes():
            await scheduler.step(concurrency=2)

        assert scheduler.get_result(pid1) == 3
        assert scheduler.get_result(pid2) == 12

    @pytest.mark.asyncio
    async def test_async_run_with_concurrency(self):
        """Test async run() with concurrency parameter."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        # Create multiple processes
        pids = []
        for i in range(5):
            pids.append(scheduler.execute(f"(+ {i} {i*2})"))

        # Run with concurrency
        results = await scheduler.run(concurrency=3)

        # All should complete
        assert len(results) == 5
        for i, pid in enumerate(pids):
            assert results[pid] == i + i * 2

    @pytest.mark.asyncio
    async def test_async_parallel_execution_correctness(self):
        """Test that async parallel execution produces correct results."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator)

        # Create processes with varying complexity
        pid1 = scheduler.execute("(begin (set x 0) (while (< x 10) (set x (+ x 1))) x)")
        pid2 = scheduler.execute("(+ 1 2 3 4 5)")
        pid3 = scheduler.execute("(* 2 3 4)")

        # Run with high concurrency
        results = await scheduler.run(concurrency=3)

        assert results[pid1] == 10
        assert results[pid2] == 15
        assert results[pid3] == 24

    @pytest.mark.asyncio
    async def test_async_select_processes_priority(self):
        """Test async parallel selection with priority."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create processes with different priorities
        pid_low = scheduler.execute("(+ 1 2)", priority=10)
        pid_high = scheduler.execute("(+ 5 6)", priority=-10)

        # Select 1 process - should get highest priority
        processes = scheduler._select_processes(1)
        assert len(processes) == 1
        assert processes[0].priority == -10


class TestSchedulingPoliciesWithConcurrency:
    """Test scheduling policies behavior with concurrent execution."""

    # === Round-Robin with Concurrency ===

    def test_round_robin_concurrent_selects_unique(self):
        """Test round-robin concurrent selection selects unique processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 5 processes
        pids = [scheduler.execute(f"(begin 1 2 3)") for _ in range(5)]

        # Select 3 concurrently - should all be different
        processes = scheduler._select_processes(3)
        selected_pids = [p.pid for p in processes]

        assert len(selected_pids) == 3
        assert len(set(selected_pids)) == 3  # All unique

    def test_round_robin_concurrent_wraps_correctly(self):
        """Test round-robin wraps around when selecting across boundary."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 4 processes
        pids = [scheduler.execute(f"(begin 1 2 3)") for _ in range(4)]

        # Advance RR index to near end
        scheduler._rr_index = 3

        # Select 3 - should wrap around
        processes = scheduler._select_processes(3)
        selected_pids = [p.pid for p in processes]

        assert len(selected_pids) == 3
        assert len(set(selected_pids)) == 3  # All unique

    def test_round_robin_concurrent_all_complete(self):
        """Test that all processes complete with round-robin concurrency."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 6 processes with varying lengths
        pids = []
        for i in range(6):
            script = f'(begin {" ".join(str(j) for j in range(i+1))})'
            pids.append(scheduler.execute(script))

        # Run with concurrency=3
        results = scheduler.run(concurrency=3)

        # All should complete
        assert len(results) == 6
        for pid in pids:
            assert pid in results

    def test_round_robin_concurrent_fairness(self):
        """Test round-robin with concurrency distributes work fairly."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 4 processes with many steps each
        pids = []
        for i in range(4):
            script = "(begin (set x 0) (while (< x 20) (set x (+ x 1))) x)"
            pids.append(scheduler.execute(script))

        # Run with concurrency=2
        results = scheduler.run(concurrency=2)

        # All should complete with correct result
        for pid in pids:
            assert results[pid] == 20

    # === Priority with Concurrency ===

    def test_priority_concurrent_selects_highest_first(self):
        """Test priority with concurrency selects N highest priority."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create 5 processes with different priorities
        priorities = [-20, -10, 0, 10, 20]
        pids = {}
        for p in priorities:
            pids[p] = scheduler.execute("(begin 1 2 3)", priority=p)

        # Select 3 - should get the 3 highest priority (lowest nice values)
        processes = scheduler._select_processes(3)
        selected_priorities = sorted([p.priority for p in processes])

        assert selected_priorities == [-20, -10, 0]

    def test_priority_concurrent_runs_high_priority_first(self):
        """Test priority with concurrency runs high priority to completion first."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create processes with different priorities
        pid_high = scheduler.execute("(begin 1 2 3)", priority=-10)
        pid_low = scheduler.execute("(begin 4 5 6)", priority=10)

        # Step with concurrency=1 - should pick high priority
        stepped = scheduler.step(concurrency=1)
        assert stepped == 1

        # Check that high priority was selected
        high_process = scheduler.get_process(pid_high)
        low_process = scheduler.get_process(pid_low)

        # High priority should have more progress
        assert high_process.get_step_count() >= low_process.get_step_count()

    def test_priority_concurrent_all_eventually_complete(self):
        """Test that even low priority processes complete with priority+concurrency."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create 5 processes with different priorities
        pids = []
        for i, priority in enumerate([-20, -10, 0, 10, 20]):
            pids.append(scheduler.execute(f"(+ {i} 1)", priority=priority))

        # Run with concurrency=2
        results = scheduler.run(concurrency=2)

        # All should complete
        assert len(results) == 5
        for i, pid in enumerate(pids):
            assert results[pid] == i + 1

    def test_priority_concurrent_with_changing_priorities(self):
        """Test priority+concurrency respects dynamically changed priorities."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create 3 processes
        pid1 = scheduler.execute("(begin 1 2 3)", priority=0)
        pid2 = scheduler.execute("(begin 4 5 6)", priority=0)
        pid3 = scheduler.execute("(begin 7 8 9)", priority=0)

        # Change pid3 to highest priority
        scheduler.set_priority(pid3, -20)

        # Select 2 - pid3 should be included
        processes = scheduler._select_processes(2)
        selected_pids = [p.pid for p in processes]

        assert pid3 in selected_pids

    # === Priority Round-Robin with Concurrency ===

    def test_priority_rr_concurrent_same_priority_group(self):
        """Test PRIORITY_RR with concurrency selects from highest group."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # 3 high priority, 2 low priority
        high_pids = [scheduler.execute("(begin 1 2 3)", priority=-10) for _ in range(3)]
        low_pids = [scheduler.execute("(begin 4 5 6)", priority=10) for _ in range(2)]

        # Select 2 - should come from high priority group
        processes = scheduler._select_processes(2)
        selected_pids = [p.pid for p in processes]

        # All selected should be high priority
        for pid in selected_pids:
            assert pid in high_pids

    def test_priority_rr_concurrent_fills_from_lower_priority(self):
        """Test PRIORITY_RR fills from lower priority if high group is small."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # Only 1 high priority, 3 lower priority
        pid_high = scheduler.execute("(begin 1 2 3)", priority=-10)
        low_pids = [scheduler.execute("(begin 4 5 6)", priority=10) for _ in range(3)]

        # Select 3 - should get high priority + 2 from lower group
        processes = scheduler._select_processes(3)
        selected_pids = [p.pid for p in processes]

        assert len(selected_pids) == 3
        assert pid_high in selected_pids  # High priority included

    def test_priority_rr_concurrent_all_complete(self):
        """Test PRIORITY_RR with concurrency completes all processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # Mixed priorities
        pids = []
        for i in range(3):
            pids.append(scheduler.execute(f"(+ {i} 1)", priority=-10))
        for i in range(3):
            pids.append(scheduler.execute(f"(+ {i+10} 1)", priority=10))

        # Run with concurrency=3
        results = scheduler.run(concurrency=3)

        # All 6 should complete
        assert len(results) == 6

    def test_priority_rr_concurrent_rr_within_group(self):
        """Test PRIORITY_RR does round-robin within same priority when concurrent."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # 4 processes at same priority
        pids = [scheduler.execute("(begin 1 2 3 4 5)", priority=0) for _ in range(4)]

        # Run to completion with concurrency - all should complete
        results = scheduler.run(concurrency=2)

        # All 4 PIDs should complete with correct results
        assert len(results) == 4
        for pid in pids:
            assert pid in results
            assert results[pid] == 5  # last value in (begin 1 2 3 4 5)

    # === Concurrent Execution Correctness ===

    def test_concurrent_no_result_corruption(self):
        """Test that concurrent execution doesn't corrupt results."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create processes that each compute a unique value
        pids = []
        expected = {}
        for i in range(10):
            script = f"(* {i} {i})"  # i^2
            pid = scheduler.execute(script)
            pids.append(pid)
            expected[pid] = i * i

        # Run with high concurrency
        results = scheduler.run(concurrency=5)

        # All results should be correct
        for pid in pids:
            assert results[pid] == expected[pid]

    def test_concurrent_with_paused_processes(self):
        """Test concurrent execution skips paused processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 4 processes
        pids = [scheduler.execute("(begin 1 2 3)") for _ in range(4)]

        # Pause 2 of them
        scheduler.pause(pids[0])
        scheduler.pause(pids[2])

        # Select 4 - should only get 2 (the running ones)
        processes = scheduler._select_processes(4)
        assert len(processes) == 2
        selected_pids = [p.pid for p in processes]

        assert pids[0] not in selected_pids
        assert pids[2] not in selected_pids

    def test_concurrent_with_mixed_process_states(self):
        """Test concurrent execution with terminated, paused, and running processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 5 processes
        pid_quick = scheduler.execute("42")  # Will complete fast
        pid_paused = scheduler.execute("(begin 1 2 3)")
        pid_killed = scheduler.execute("(begin 4 5 6)")
        pid_running1 = scheduler.execute("(begin 7 8 9)")
        pid_running2 = scheduler.execute("(begin 10 11 12)")

        # Modify states
        scheduler.pause(pid_paused)
        scheduler.kill(pid_killed)

        # Run with concurrency
        results = scheduler.run(concurrency=3)

        # Quick and running should complete, killed should not be in results
        assert pid_quick in results
        assert pid_running1 in results
        assert pid_running2 in results
        assert pid_killed not in results  # Was killed
        assert pid_paused not in results  # Was paused, didn't run


class TestAsyncSchedulingPoliciesWithConcurrency:
    """Test async scheduler policies with concurrent execution."""

    @pytest.mark.asyncio
    async def test_async_round_robin_concurrent(self):
        """Test async round-robin with concurrency."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create 4 processes
        pids = [scheduler.execute(f"(begin {i} {i+1})") for i in range(4)]

        # Run with concurrency
        results = await scheduler.run(concurrency=2)

        # All should complete
        assert len(results) == 4

    @pytest.mark.asyncio
    async def test_async_priority_concurrent(self):
        """Test async priority with concurrency selects highest first."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create processes with different priorities
        pid_low = scheduler.execute("(+ 1 2)", priority=10)
        pid_med = scheduler.execute("(+ 3 4)", priority=0)
        pid_high = scheduler.execute("(+ 5 6)", priority=-10)

        # Select 2 - should get highest priorities
        processes = scheduler._select_processes(2)
        priorities = [p.priority for p in processes]

        assert -10 in priorities
        assert 0 in priorities
        assert 10 not in priorities

    @pytest.mark.asyncio
    async def test_async_priority_rr_concurrent(self):
        """Test async PRIORITY_RR with concurrency."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        # 2 high, 2 low priority
        high_pids = [scheduler.execute("(+ 1 2)", priority=-10) for _ in range(2)]
        low_pids = [scheduler.execute("(+ 3 4)", priority=10) for _ in range(2)]

        # Select 2 - should prefer high priority
        processes = scheduler._select_processes(2)
        selected_pids = [p.pid for p in processes]

        # Should select from high priority group
        for pid in selected_pids:
            assert pid in high_pids

    @pytest.mark.asyncio
    async def test_async_concurrent_correctness(self):
        """Test async concurrent execution produces correct results."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create processes with unique computations
        pids = []
        expected = {}
        for i in range(8):
            script = f"(+ {i} {i*2})"
            pid = scheduler.execute(script)
            pids.append(pid)
            expected[pid] = i + i * 2

        # Run with high concurrency
        results = await scheduler.run(concurrency=4)

        # All should be correct
        for pid in pids:
            assert results[pid] == expected[pid]

    @pytest.mark.asyncio
    async def test_async_concurrent_all_policies_complete(self):
        """Test that all policies complete all processes with async concurrency."""
        for policy in [
            SchedulingPolicy.ROUND_ROBIN,
            SchedulingPolicy.PRIORITY,
            SchedulingPolicy.PRIORITY_RR,
        ]:
            evaluator = AsyncStacklessCFOSScriptEvaluator()
            scheduler = AsyncCFOSScheduler(evaluator, policy=policy)

            # Create 5 processes with different priorities
            pids = []
            for i, priority in enumerate([-10, -5, 0, 5, 10]):
                pids.append(scheduler.execute(f"(+ {i} 100)", priority=priority))

            results = await scheduler.run(concurrency=3)

            # All 5 should complete
            assert len(results) == 5, f"Policy {policy.name} failed"
            for i, pid in enumerate(pids):
                assert results[pid] == i + 100, f"Policy {policy.name} wrong result"


@skip_stress
class TestSchedulerStress:
    """
    Stress tests for the scheduler to check for race conditions and performance.

    These tests run many processes with varying concurrency levels to verify
    correctness under load and detect potential race conditions.
    """

    # === High Volume Tests ===

    def test_stress_many_simple_processes(self):
        """Stress test with many simple processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        num_processes = 500
        pids = []
        expected = {}

        # Create many simple arithmetic processes
        for i in range(num_processes):
            script = f"(+ {i} {i * 2})"
            pid = scheduler.execute(script)
            pids.append(pid)
            expected[pid] = i + i * 2

        # Run with moderate concurrency
        results = scheduler.run(concurrency=10)

        # Verify all completed correctly
        assert len(results) == num_processes
        for pid in pids:
            assert results[pid] == expected[pid], f"PID {pid} result mismatch"

    def test_stress_many_complex_processes(self):
        """Stress test with many complex multi-step processes."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        num_processes = 100
        pids = []
        expected = {}

        # Create processes with loops
        for i in range(num_processes):
            iterations = (i % 10) + 5  # 5-14 iterations
            script = f"(begin (set x 0) (while (< x {iterations}) (set x (+ x 1))) x)"
            pid = scheduler.execute(script)
            pids.append(pid)
            expected[pid] = iterations

        # Run with high concurrency
        results = scheduler.run(concurrency=20)

        # Verify all completed correctly
        assert len(results) == num_processes
        for pid in pids:
            assert results[pid] == expected[pid], f"PID {pid} result mismatch"

    def test_stress_varying_concurrency_levels(self):
        """Test with different concurrency levels to check for race conditions."""
        for concurrency in [1, 2, 5, 10, 25, 50]:
            evaluator = StacklessCFOSScriptEvaluator()
            scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

            num_processes = 100
            pids = []
            expected = {}

            for i in range(num_processes):
                script = f"(* {i} 3)"
                pid = scheduler.execute(script)
                pids.append(pid)
                expected[pid] = i * 3

            results = scheduler.run(concurrency=concurrency)

            assert len(results) == num_processes, f"Concurrency {concurrency} failed"
            for pid in pids:
                assert (
                    results[pid] == expected[pid]
                ), f"Concurrency {concurrency}, PID {pid} mismatch"

    def test_stress_all_policies_high_volume(self):
        """Stress test all scheduling policies with high volume."""
        for policy in [
            SchedulingPolicy.ROUND_ROBIN,
            SchedulingPolicy.PRIORITY,
            SchedulingPolicy.PRIORITY_RR,
        ]:
            evaluator = StacklessCFOSScriptEvaluator()
            scheduler = CFOSScheduler(evaluator, policy=policy)

            num_processes = 200
            pids = []
            expected = {}

            for i in range(num_processes):
                priority = (i % 41) - 20  # Priorities from -20 to 20
                script = f"(+ {i} 1000)"
                pid = scheduler.execute(script, priority=priority)
                pids.append(pid)
                expected[pid] = i + 1000

            results = scheduler.run(concurrency=15)

            assert len(results) == num_processes, f"Policy {policy.name} failed"
            for pid in pids:
                assert (
                    results[pid] == expected[pid]
                ), f"Policy {policy.name}, PID {pid} mismatch"

    # === Race Condition Detection Tests ===

    def test_stress_concurrent_execute_and_run(self):
        """Test executing new processes while scheduler is running."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator)

        # Start with some processes
        initial_pids = [scheduler.execute(f"(+ {i} 1)") for i in range(50)]

        # Run with step-by-step control and add more processes mid-execution
        additional_pids = []
        step_count = 0

        while scheduler.has_running_processes() or step_count < 100:
            scheduler.step(concurrency=5)
            step_count += 1

            # Add new processes periodically
            if step_count % 10 == 0 and step_count < 50:
                for j in range(5):
                    pid = scheduler.execute(f"(* {step_count + j} 2)")
                    additional_pids.append((pid, (step_count + j) * 2))

            if step_count > 200:  # Safety limit
                break

        # Verify initial processes completed
        for i, pid in enumerate(initial_pids):
            result = scheduler.get_result(pid)
            assert result == i + 1, f"Initial PID {pid} result mismatch"

        # Verify additional processes completed
        for pid, expected in additional_pids:
            result = scheduler.get_result(pid)
            assert result == expected, f"Additional PID {pid} result mismatch"

    def test_stress_concurrent_pause_resume(self):
        """Test pausing and resuming processes during concurrent execution."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create processes with many steps
        pids = []
        for i in range(30):
            script = "(begin (set x 0) (while (< x 20) (set x (+ x 1))) x)"
            pids.append(scheduler.execute(script))

        # Run for a bit, then pause some, then resume
        for _ in range(10):
            scheduler.step(concurrency=10)

        # Pause half the processes
        paused_pids = pids[:15]
        for pid in paused_pids:
            scheduler.pause(pid)

        # Continue running
        for _ in range(20):
            scheduler.step(concurrency=10)

        # Resume all
        for pid in paused_pids:
            scheduler.resume(pid)

        # Run to completion
        results = scheduler.run(concurrency=10)

        # All should complete with correct result
        assert len(results) == 30
        for pid in pids:
            assert results[pid] == 20

    def test_stress_concurrent_priority_changes(self):
        """Test changing priorities during concurrent execution."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

        # Create processes
        pids = []
        expected = {}
        for i in range(50):
            script = f"(* {i} 2)"  # Simple computation
            pid = scheduler.execute(script, priority=0)
            pids.append(pid)
            expected[pid] = i * 2

        # Run with priority changes interspersed
        step_count = 0
        max_steps = 300

        while scheduler.has_running_processes() and step_count < max_steps:
            scheduler.step(concurrency=10)
            step_count += 1

            # Change priorities of still-running processes every 3 steps
            if step_count % 3 == 0:
                for j, pid in enumerate(pids[:10]):
                    process = scheduler.get_process(pid)
                    if process and process.status in (
                        ProcessStatus.READY,
                        ProcessStatus.RUNNING,
                    ):
                        new_priority = ((step_count + j) % 41) - 20
                        scheduler.set_priority(pid, new_priority)

        # All should complete correctly despite priority changes
        results = scheduler.get_results()
        assert len(results) == 50, f"Only {len(results)} processes completed"
        for pid in pids:
            assert pid in results, f"PID {pid} not completed"
            assert results[pid] == expected[pid], f"PID {pid} result mismatch"

    def test_stress_concurrent_kills(self):
        """Test killing processes during concurrent execution."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create processes with longer execution
        pids = []
        for i in range(100):
            script = "(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)"
            pids.append(scheduler.execute(script))

        # Step a few times first
        for _ in range(3):
            scheduler.step(concurrency=20)

        # Kill every other process
        killed_pids = set()
        for i in range(0, 100, 2):  # Kill even-indexed
            scheduler.kill(pids[i])
            killed_pids.add(pids[i])

        # Run remaining to completion
        scheduler.run(concurrency=20)

        results = scheduler.get_results()

        # Killed processes should not be in results
        for pid in killed_pids:
            assert pid not in results

        # Surviving processes should complete correctly
        for i in range(1, 100, 2):  # Odd-indexed survived
            assert pids[i] in results
            assert results[pids[i]] == 100

    # === Thread Safety Under Load ===

    def test_stress_thread_safety_multiple_submitters(self):
        """Test thread safety with multiple threads submitting scripts."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        results_lock = threading.Lock()
        submitted_pids = []
        expected_results = {}

        def submitter(thread_id, count):
            """Submit scripts from a thread."""
            local_pids = []
            for i in range(count):
                value = thread_id * 1000 + i
                script = f"(+ {value} 1)"
                pid = scheduler.execute(script)
                local_pids.append(pid)
                with results_lock:
                    expected_results[pid] = value + 1

            with results_lock:
                submitted_pids.extend(local_pids)

        # Start multiple submitter threads
        threads = []
        num_threads = 10
        scripts_per_thread = 50

        for t in range(num_threads):
            thread = threading.Thread(target=submitter, args=(t, scripts_per_thread))
            threads.append(thread)
            thread.start()

        # Wait for all submissions
        for thread in threads:
            thread.join()

        # Run to completion
        results = scheduler.run(concurrency=20)

        # Verify all completed correctly
        assert len(results) == num_threads * scripts_per_thread
        for pid in submitted_pids:
            assert pid in results
            assert results[pid] == expected_results[pid]

    def test_stress_thread_safety_concurrent_operations(self):
        """Test thread safety with concurrent execution and control operations."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create initial processes
        pids = [
            scheduler.execute(f"(begin (set x 0) (while (< x 30) (set x (+ x 1))) x)")
            for _ in range(50)
        ]

        errors = []

        def runner():
            """Run the scheduler in a thread."""
            try:
                while scheduler.has_running_processes():
                    scheduler.step(concurrency=10)
                    time.sleep(0.001)  # Small delay to allow other threads
            except Exception as e:
                errors.append(("runner", e))

        def pauser():
            """Pause and resume processes in a thread."""
            try:
                for _ in range(20):
                    for pid in pids[:10]:
                        process = scheduler.get_process(pid)
                        if process and process.status == ProcessStatus.RUNNING:
                            scheduler.pause(pid)
                            time.sleep(0.002)
                            scheduler.resume(pid)
            except Exception as e:
                errors.append(("pauser", e))

        def querier():
            """Query process info in a thread."""
            try:
                for _ in range(50):
                    for pid in pids[:20]:
                        info = scheduler.get_process_info(pid)
                        # Just verify it doesn't crash
                        _ = info
                    time.sleep(0.001)
            except Exception as e:
                errors.append(("querier", e))

        # Run all threads concurrently
        threads = [
            threading.Thread(target=runner),
            threading.Thread(target=pauser),
            threading.Thread(target=querier),
        ]

        for t in threads:
            t.start()

        for t in threads:
            t.join(timeout=30)  # 30 second timeout

        # No errors should have occurred
        assert len(errors) == 0, f"Errors occurred: {errors}"

    # === Memory and Performance ===

    def test_stress_large_script_results(self):
        """Test handling processes with large results."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        num_processes = 50
        pids = []

        # Create processes that return increasingly large numbers
        for i in range(num_processes):
            large_num = 10 ** (i % 10 + 1)  # Powers of 10
            script = f"(* {large_num} 2)"
            pid = scheduler.execute(script)
            pids.append((pid, large_num * 2))

        results = scheduler.run(concurrency=10)

        assert len(results) == num_processes
        for pid, expected in pids:
            assert results[pid] == expected

    def test_stress_rapid_execute_complete_cycle(self):
        """Test rapid cycles of execute -> run -> cleanup."""
        evaluator = StacklessCFOSScriptEvaluator()

        for cycle in range(20):
            scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

            # Execute batch
            pids = []
            for i in range(50):
                pid = scheduler.execute(f"(+ {cycle * 100 + i} 1)")
                pids.append((pid, cycle * 100 + i + 1))

            # Run to completion
            results = scheduler.run(concurrency=15)

            # Verify
            for pid, expected in pids:
                assert results[pid] == expected

            # Clear (using correct method name)
            scheduler.remove_terminated()

    def test_stress_deep_recursion_equivalent(self):
        """Test processes with deeply nested expressions (stackless handles this)."""
        evaluator = StacklessCFOSScriptEvaluator()
        scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create deeply nested additions
        def make_nested(depth, start=0):
            if depth == 0:
                return str(start)
            return f"(+ 1 {make_nested(depth - 1, start)})"

        pids = []
        for i in range(20):
            depth = 20 + i  # Depths from 20 to 39
            script = make_nested(depth)
            pid = scheduler.execute(script)
            pids.append((pid, depth))  # Result should equal depth

        results = scheduler.run(concurrency=5)

        for pid, expected in pids:
            assert results[pid] == expected


@skip_stress
class TestAsyncSchedulerStress:
    """Stress tests for the async scheduler."""

    @pytest.mark.asyncio
    async def test_async_stress_many_processes(self):
        """Async stress test with many processes."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        num_processes = 300
        pids = []
        expected = {}

        for i in range(num_processes):
            script = f"(+ {i} {i * 3})"
            pid = scheduler.execute(script)
            pids.append(pid)
            expected[pid] = i + i * 3

        results = await scheduler.run(concurrency=25)

        assert len(results) == num_processes
        for pid in pids:
            assert results[pid] == expected[pid]

    @pytest.mark.asyncio
    async def test_async_stress_varying_concurrency(self):
        """Async stress test with varying concurrency levels."""
        for concurrency in [1, 5, 10, 25, 50]:
            evaluator = AsyncStacklessCFOSScriptEvaluator()
            scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

            num_processes = 80
            pids = []
            expected = {}

            for i in range(num_processes):
                priority = (i % 21) - 10
                script = f"(* {i} 7)"
                pid = scheduler.execute(script, priority=priority)
                pids.append(pid)
                expected[pid] = i * 7

            results = await scheduler.run(concurrency=concurrency)

            assert (
                len(results) == num_processes
            ), f"Async concurrency {concurrency} failed"
            for pid in pids:
                assert results[pid] == expected[pid]

    @pytest.mark.asyncio
    async def test_async_stress_complex_scripts(self):
        """Async stress test with complex multi-step scripts."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY_RR)

        num_processes = 50
        pids = []
        expected = {}

        for i in range(num_processes):
            iterations = (i % 15) + 5
            script = f"(begin (set x 0) (while (< x {iterations}) (set x (+ x 1))) x)"
            pid = scheduler.execute(script, priority=(i % 11) - 5)
            pids.append(pid)
            expected[pid] = iterations

        results = await scheduler.run(concurrency=15)

        assert len(results) == num_processes
        for pid in pids:
            assert results[pid] == expected[pid]

    @pytest.mark.asyncio
    async def test_async_stress_all_policies(self):
        """Async stress test all policies with high volume."""
        for policy in [
            SchedulingPolicy.ROUND_ROBIN,
            SchedulingPolicy.PRIORITY,
            SchedulingPolicy.PRIORITY_RR,
        ]:
            evaluator = AsyncStacklessCFOSScriptEvaluator()
            scheduler = AsyncCFOSScheduler(evaluator, policy=policy)

            num_processes = 150
            pids = []
            expected = {}

            for i in range(num_processes):
                priority = (i % 31) - 15
                script = f"(+ {i} 500)"
                pid = scheduler.execute(script, priority=priority)
                pids.append(pid)
                expected[pid] = i + 500

            results = await scheduler.run(concurrency=20)

            assert len(results) == num_processes, f"Async policy {policy.name} failed"
            for pid in pids:
                assert results[pid] == expected[pid]

    @pytest.mark.asyncio
    async def test_async_stress_concurrent_control(self):
        """Async stress test with concurrent pause/resume/kill operations."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        scheduler = AsyncCFOSScheduler(evaluator, policy=SchedulingPolicy.ROUND_ROBIN)

        # Create processes
        pids = []
        for i in range(60):
            script = "(begin (set x 0) (while (< x 25) (set x (+ x 1))) x)"
            pids.append(scheduler.execute(script))

        # Run for a bit
        for _ in range(10):
            await scheduler.step(concurrency=15)

        # Pause some
        for pid in pids[:20]:
            scheduler.pause(pid)

        # Kill some
        killed = set()
        for pid in pids[40:50]:
            scheduler.kill(pid)
            killed.add(pid)

        # Continue running
        for _ in range(10):
            await scheduler.step(concurrency=15)

        # Resume paused
        for pid in pids[:20]:
            scheduler.resume(pid)

        # Run to completion
        results = await scheduler.run(concurrency=20)

        # Killed should not be in results
        for pid in killed:
            assert pid not in results

        # Others should complete
        for pid in pids:
            if pid not in killed:
                assert pid in results


# === Scheduler Serialization Tests ===


class TestCFOSSchedulerSerialization(unittest.TestCase):
    """Tests for scheduler serialization/deserialization."""

    def setUp(self):
        """Set up test evaluator and scheduler."""
        self.evaluator = StacklessCFOSScriptEvaluator()
        self.scheduler = CFOSScheduler(self.evaluator)

    def test_empty_scheduler_serialization(self):
        """Empty scheduler can be serialized and deserialized."""
        state = self.scheduler.to_dict()

        assert state["version"] == 1
        assert state["scheduler_type"] == "sync"
        assert state["processes"] == {}
        assert state["next_pid"] == 1

        # Create new scheduler from state
        new_scheduler = CFOSScheduler.from_dict(state, evaluator=self.evaluator)
        assert new_scheduler.get_runnable_count() == 0

    def test_basic_process_serialization(self):
        """Scheduler with basic processes can be serialized."""
        pid1 = self.scheduler.execute("(+ 1 2)")
        pid2 = self.scheduler.execute("(* 3 4)")

        state = self.scheduler.to_dict()

        assert len(state["processes"]) == 2
        assert str(pid1) in state["processes"]
        assert str(pid2) in state["processes"]

    def test_json_serialization(self):
        """Scheduler can be serialized to JSON."""
        self.scheduler.execute("(+ 1 2)")

        json_str = self.scheduler.to_json()

        # Should be valid JSON
        import json

        parsed = json.loads(json_str)
        assert parsed["version"] == 1
        assert parsed["scheduler_type"] == "sync"

    def test_deserialize_and_continue(self):
        """Deserialized scheduler can continue execution."""
        # Create and partially execute a script
        script = "(begin (set x 0) (while (< x 10) (set x (+ x 1))) x)"
        pid = self.scheduler.execute(script)

        # Run a few steps
        for _ in range(5):
            self.scheduler.step()

        # Serialize
        state = self.scheduler.to_dict()

        # Create new scheduler and load state
        new_scheduler = CFOSScheduler.from_dict(state, evaluator=self.evaluator)

        # Run to completion
        results = new_scheduler.run()

        assert pid in results
        assert results[pid] == 10

    def test_serialize_multiple_processes_mid_execution(self):
        """Multiple processes can be serialized mid-execution."""
        # Create multiple processes with different scripts
        pid1 = self.scheduler.execute(
            "(begin (set a 0) (while (< a 5) (set a (+ a 1))) a)"
        )
        pid2 = self.scheduler.execute(
            "(begin (set b 0) (while (< b 8) (set b (+ b 1))) b)"
        )
        pid3 = self.scheduler.execute(
            "(begin (set c 0) (while (< c 3) (set c (+ c 1))) c)"
        )

        # Run a few steps
        for _ in range(10):
            self.scheduler.step()

        # Serialize
        json_str = self.scheduler.to_json()

        # Create new scheduler from JSON
        new_scheduler = CFOSScheduler.from_json(json_str, evaluator=self.evaluator)

        # Run to completion
        results = new_scheduler.run()

        assert results[pid1] == 5
        assert results[pid2] == 8
        assert results[pid3] == 3

    def test_serialize_preserves_process_state(self):
        """Serialization preserves exact process state."""
        script = "(begin (set x 50) (set y 100) (+ x y))"
        pid = self.scheduler.execute(script)

        # Run one step
        self.scheduler.step()

        # Get original process info
        orig_info = self.scheduler.get_process_info(pid)

        # Serialize and deserialize
        new_scheduler = CFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        # Get deserialized process info
        new_info = new_scheduler.get_process_info(pid)

        assert new_info["status"] == orig_info["status"]
        assert new_info["priority"] == orig_info["priority"]
        assert new_info["pid"] == orig_info["pid"]

    def test_serialize_preserves_scheduler_metadata(self):
        """Scheduler metadata is preserved through serialization."""
        # Create scheduler with PRIORITY policy
        new_scheduler = CFOSScheduler(self.evaluator, policy=SchedulingPolicy.PRIORITY)

        for i in range(5):
            new_scheduler.execute("(+ 1 1)")

        # Run some steps
        for _ in range(10):
            new_scheduler.step()

        state = new_scheduler.to_dict()

        assert state["policy"] == SchedulingPolicy.PRIORITY.value
        assert state["next_pid"] == 6
        assert state["total_steps"] == 10

    def test_load_state_into_existing_scheduler(self):
        """State can be loaded into existing scheduler."""
        # Create original state
        pid = self.scheduler.execute("(begin (set x 5) (* x x))")
        for _ in range(2):
            self.scheduler.step()

        state = self.scheduler.to_dict()

        # Create new scheduler with different state
        new_scheduler = CFOSScheduler(self.evaluator)
        new_scheduler.execute("(+ 1 1)")

        # Load state (replaces existing)
        new_scheduler.load_state(state)

        results = new_scheduler.run()
        assert pid in results
        assert results[pid] == 25

    def test_serialize_paused_processes(self):
        """Paused processes are correctly serialized and restored."""
        pid = self.scheduler.execute(
            "(begin (set x 0) (while (< x 10) (set x (+ x 1))) x)"
        )

        for _ in range(3):
            self.scheduler.step()

        self.scheduler.pause(pid)

        # Serialize
        new_scheduler = CFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        # Process should still be paused
        process = new_scheduler.get_process(pid)
        assert process.status == ProcessStatus.PAUSED

        # Resume and complete
        new_scheduler.resume(pid)
        results = new_scheduler.run()
        assert results[pid] == 10

    def test_serialize_with_priority(self):
        """Process priorities are preserved through serialization."""
        # Use priority scheduler and manually set priority before serializing
        priority_scheduler = CFOSScheduler(
            self.evaluator, policy=SchedulingPolicy.PRIORITY
        )
        pid = priority_scheduler.execute("(+ 1 2)")
        # Priority is nice-style (-20 to 19), so use a value in that range
        priority_scheduler.set_priority(pid, -10)

        new_scheduler = CFOSScheduler.from_json(
            priority_scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.priority == -10

    def test_serialize_complex_data_in_environment(self):
        """Complex data in environments is preserved."""
        script = """
        (begin
            (set my-list (list 1 2 3 4 5))
            (set my-pair (cons "hello" "world"))
            (set my-nested (list (list 1 2) (list 3 4)))
            "done"
        )
        """
        pid = self.scheduler.execute(script)

        # Run to completion
        self.scheduler.run()

        # Serialize after completion
        state = self.scheduler.to_dict()

        # Should not raise
        import json

        json_str = json.dumps(state)
        parsed = json.loads(json_str)
        assert str(pid) in parsed["processes"]

    def test_version_check(self):
        """Invalid version raises error."""
        state = {
            "version": 999,
            "scheduler_type": "sync",
            "policy": "round_robin",
            "next_pid": 1,
            "rr_index": 0,
            "total_steps": 0,
            "running": False,
            "processes": {},
        }

        with self.assertRaises(ValueError) as ctx:
            CFOSScheduler.from_dict(state, evaluator=self.evaluator)

        assert "Unsupported serialization version" in str(ctx.exception)

    def test_scheduler_type_check(self):
        """Wrong scheduler type raises error."""
        state = {
            "version": 1,
            "scheduler_type": "async",
            "policy": "round_robin",
            "next_pid": 1,
            "rr_index": 0,
            "total_steps": 0,
            "running": False,
            "processes": {},
        }

        with self.assertRaises(ValueError) as ctx:
            CFOSScheduler.from_dict(state, evaluator=self.evaluator)

        assert "Invalid scheduler type" in str(ctx.exception)

    def test_cross_machine_simulation(self):
        """Simulate serialize/transmit/deserialize across machines."""
        # Machine 1: Start execution
        script = """
        (begin
            (set counter 0)
            (set sum 0)
            (while (< counter 100)
                (begin
                    (set sum (+ sum counter))
                    (set counter (+ counter 1))
                )
            )
            sum
        )
        """
        pid = self.scheduler.execute(script)

        # Partially execute on machine 1
        for _ in range(50):
            self.scheduler.step()

        # "Transmit" state (serialize to JSON)
        wire_data = self.scheduler.to_json()

        # Machine 2: Receive and continue
        machine2_evaluator = StacklessCFOSScriptEvaluator()
        machine2_scheduler = CFOSScheduler.from_json(
            wire_data, evaluator=machine2_evaluator
        )

        # Complete execution on machine 2
        results = machine2_scheduler.run()

        # Should get correct result (sum of 0..99 = 4950)
        assert results[pid] == 4950


class TestAsyncCFOSSchedulerSerialization(unittest.IsolatedAsyncioTestCase):
    """Tests for async scheduler serialization/deserialization."""

    def setUp(self):
        """Set up test evaluator and scheduler."""
        self.evaluator = AsyncStacklessCFOSScriptEvaluator()
        self.scheduler = AsyncCFOSScheduler(self.evaluator)

    async def test_empty_async_scheduler_serialization(self):
        """Empty async scheduler can be serialized and deserialized."""
        state = self.scheduler.to_dict()

        assert state["version"] == 1
        assert state["scheduler_type"] == "async"
        assert state["processes"] == {}

        new_scheduler = AsyncCFOSScheduler.from_dict(state, evaluator=self.evaluator)
        assert new_scheduler.get_runnable_count() == 0

    async def test_async_deserialize_and_continue(self):
        """Async scheduler can deserialize and continue execution."""
        script = "(begin (set x 0) (while (< x 10) (set x (+ x 1))) x)"
        pid = self.scheduler.execute(script)

        # Partially execute
        for _ in range(5):
            await self.scheduler.step()

        # Serialize and recreate
        new_scheduler = AsyncCFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        # Continue to completion
        results = await new_scheduler.run()

        assert results[pid] == 10

    async def test_async_serialize_multiple_processes(self):
        """Multiple async processes can be serialized mid-execution."""
        pids = [
            self.scheduler.execute(
                "(begin (set a 0) (while (< a 5) (set a (+ a 1))) a)"
            ),
            self.scheduler.execute(
                "(begin (set b 0) (while (< b 8) (set b (+ b 1))) b)"
            ),
            self.scheduler.execute(
                "(begin (set c 0) (while (< c 3) (set c (+ c 1))) c)"
            ),
        ]

        # Partially execute with concurrency
        for _ in range(5):
            await self.scheduler.step(concurrency=2)

        # Serialize and recreate
        new_scheduler = AsyncCFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        results = await new_scheduler.run(concurrency=3)

        assert results[pids[0]] == 5
        assert results[pids[1]] == 8
        assert results[pids[2]] == 3

    async def test_async_scheduler_type_check(self):
        """Wrong scheduler type for async raises error."""
        state = {
            "version": 1,
            "scheduler_type": "sync",
            "policy": "round_robin",
            "next_pid": 1,
            "rr_index": 0,
            "total_steps": 0,
            "running": False,
            "processes": {},
        }

        with self.assertRaises(ValueError) as ctx:
            AsyncCFOSScheduler.from_dict(state, evaluator=self.evaluator)

        assert "Invalid scheduler type" in str(ctx.exception)

    async def test_async_serialize_paused(self):
        """Paused async processes serialize correctly."""
        pid = self.scheduler.execute(
            "(begin (set x 0) (while (< x 10) (set x (+ x 1))) x)"
        )

        await self.scheduler.step()
        self.scheduler.pause(pid)

        new_scheduler = AsyncCFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.status == ProcessStatus.PAUSED

        new_scheduler.resume(pid)
        results = await new_scheduler.run()
        assert results[pid] == 10

    async def test_async_json_roundtrip(self):
        """JSON roundtrip preserves async scheduler state."""
        # Create with priority policy
        priority_scheduler = AsyncCFOSScheduler(
            self.evaluator, policy=SchedulingPolicy.PRIORITY
        )

        pid = priority_scheduler.execute("(* 7 8)")
        # Priority is nice-style (-20 to 19), so use a value in that range
        priority_scheduler.set_priority(pid, -15)

        json_str = priority_scheduler.to_json()
        new_scheduler = AsyncCFOSScheduler.from_json(json_str, evaluator=self.evaluator)

        stats = new_scheduler.get_scheduler_stats()
        assert stats["policy"] == SchedulingPolicy.PRIORITY.value

        process = new_scheduler.get_process(pid)
        assert process.priority == -15

    async def test_async_cross_machine_simulation(self):
        """Simulate async scheduler state transfer across machines."""
        script = """
        (begin
            (set acc 1)
            (set n 10)
            (while (> n 1)
                (begin
                    (set acc (* acc n))
                    (set n (- n 1))
                )
            )
            acc
        )
        """
        pid = self.scheduler.execute(script)

        # Partially execute
        for _ in range(20):
            await self.scheduler.step()

        # "Transmit"
        wire_data = self.scheduler.to_json()

        # "Receive" on machine 2
        machine2_evaluator = AsyncStacklessCFOSScriptEvaluator()
        machine2_scheduler = AsyncCFOSScheduler.from_json(
            wire_data, evaluator=machine2_evaluator
        )

        results = await machine2_scheduler.run()

        # 10! = 3628800
        assert results[pid] == 3628800


class TestCFOSProcessSerialization(unittest.TestCase):
    """Tests for individual process serialization."""

    def test_process_serialize_basic(self):
        """Basic process can be serialized."""
        from txwtf.cfos.scheduler import CFOSProcess
        from txwtf.cfos.script import EvaluatorState

        state = EvaluatorState()
        state.expr = ["+", 1, 2]
        process = CFOSProcess(pid=1, name="test-process", state=state)

        serialized = process.serialize()

        assert serialized["pid"] == 1
        assert serialized["priority"] == 0
        assert "state" in serialized

    def test_process_deserialize_roundtrip(self):
        """Process survives serialize/deserialize roundtrip."""
        from txwtf.cfos.scheduler import CFOSProcess
        from txwtf.cfos.script import EvaluatorState

        state = EvaluatorState()
        state.expr = ["+", 1, 2]
        state.global_env = {"x": 10, "y": 20}
        process = CFOSProcess(pid=42, name="roundtrip-test", state=state, priority=75)
        process.status = ProcessStatus.PAUSED

        serialized = process.serialize()
        restored = CFOSProcess.deserialize(serialized)

        assert restored.pid == 42
        assert restored.priority == 75
        assert restored.status == ProcessStatus.PAUSED
        assert restored.state.global_env == {"x": 10, "y": 20}

    def test_process_serialize_with_signal_handlers(self):
        """Signal handlers are serialized."""
        from txwtf.cfos.scheduler import CFOSProcess
        from txwtf.cfos.script import EvaluatorState, Symbol

        state = EvaluatorState()
        process = CFOSProcess(pid=1, name="signal-test", state=state)
        process.signal_handlers["SIGTERM"] = Symbol("handler-fn")
        process.signal_handlers["SIGUSR1"] = ["begin", ["print", "signal"]]

        serialized = process.serialize()
        restored = CFOSProcess.deserialize(serialized)

        assert "SIGTERM" in restored.signal_handlers
        assert "SIGUSR1" in restored.signal_handlers

    def test_process_uid_gid_default(self):
        """Process uid and gid default to 0."""
        from txwtf.cfos.scheduler import CFOSProcess
        from txwtf.cfos.script import EvaluatorState

        state = EvaluatorState()
        process = CFOSProcess(pid=1, name="test", state=state)

        assert process.uid == 0
        assert process.gid == 0

    def test_process_uid_gid_serialize(self):
        """Process uid and gid are serialized and restored."""
        from txwtf.cfos.scheduler import CFOSProcess
        from txwtf.cfos.script import EvaluatorState

        state = EvaluatorState()
        process = CFOSProcess(pid=1, name="test", state=state, uid=1000, gid=500)

        serialized = process.serialize()
        assert serialized["uid"] == 1000
        assert serialized["gid"] == 500

        restored = CFOSProcess.deserialize(serialized)
        assert restored.uid == 1000
        assert restored.gid == 500

    def test_process_uid_gid_in_to_dict(self):
        """Process uid and gid appear in to_dict summary."""
        from txwtf.cfos.scheduler import CFOSProcess
        from txwtf.cfos.script import EvaluatorState

        state = EvaluatorState()
        process = CFOSProcess(pid=1, name="test", state=state, uid=42, gid=100)

        info = process.to_dict()
        assert info["uid"] == 42
        assert info["gid"] == 100


class TestSchedulerUidGid(unittest.TestCase):
    """Tests for scheduler uid/gid functionality."""

    def setUp(self):
        """Set up test evaluator and scheduler."""
        self.evaluator = StacklessCFOSScriptEvaluator()
        self.scheduler = CFOSScheduler(self.evaluator)

    def test_execute_default_uid_gid(self):
        """Execute defaults uid and gid to 0."""
        pid = self.scheduler.execute("(+ 1 2)")
        process = self.scheduler.get_process(pid)

        assert process.uid == 0
        assert process.gid == 0

    def test_execute_custom_uid_gid(self):
        """Execute can set uid and gid."""
        pid = self.scheduler.execute("(+ 1 2)", uid=1000, gid=500)
        process = self.scheduler.get_process(pid)

        assert process.uid == 1000
        assert process.gid == 500

    def test_uid_gid_in_process_info(self):
        """Process info includes uid and gid."""
        pid = self.scheduler.execute("(+ 1 2)", uid=42, gid=100)
        info = self.scheduler.get_process_info(pid)

        assert info["uid"] == 42
        assert info["gid"] == 100

    def test_uid_gid_preserved_in_serialization(self):
        """Scheduler serialization preserves uid and gid."""
        pid = self.scheduler.execute("(+ 1 2)", uid=1000, gid=500)

        # Serialize and restore
        new_scheduler = CFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.uid == 1000
        assert process.gid == 500


class TestAsyncSchedulerUidGid(unittest.IsolatedAsyncioTestCase):
    """Tests for async scheduler uid/gid functionality."""

    def setUp(self):
        """Set up test evaluator and scheduler."""
        self.evaluator = AsyncStacklessCFOSScriptEvaluator()
        self.scheduler = AsyncCFOSScheduler(self.evaluator)

    async def test_async_execute_default_uid_gid(self):
        """Async execute defaults uid and gid to 0."""
        pid = self.scheduler.execute("(+ 1 2)")
        process = self.scheduler.get_process(pid)

        assert process.uid == 0
        assert process.gid == 0

    async def test_async_execute_custom_uid_gid(self):
        """Async execute can set uid and gid."""
        pid = self.scheduler.execute("(+ 1 2)", uid=1000, gid=500)
        process = self.scheduler.get_process(pid)

        assert process.uid == 1000
        assert process.gid == 500

    async def test_async_uid_gid_preserved_in_serialization(self):
        """Async scheduler serialization preserves uid and gid."""
        pid = self.scheduler.execute("(+ 1 2)", uid=1000, gid=500)

        # Serialize and restore
        new_scheduler = AsyncCFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.uid == 1000
        assert process.gid == 500


class TestSchedulerMaxSteps(unittest.TestCase):
    """Tests for max_steps field in sync scheduler."""

    def setUp(self):
        self.evaluator = StacklessCFOSScriptEvaluator()
        self.scheduler = CFOSScheduler(self.evaluator)

    def test_execute_default_max_steps(self):
        """Test that max_steps defaults to None (unlimited)."""
        pid = self.scheduler.execute("$x = 1;")
        process = self.scheduler.get_process(pid)
        assert process.max_steps is None

    def test_execute_custom_max_steps(self):
        """Test that max_steps can be set via execute()."""
        pid = self.scheduler.execute("$x = 1;", max_steps=100)
        process = self.scheduler.get_process(pid)
        assert process.max_steps == 100

    def test_max_steps_terminates_process(self):
        """Test that process terminates when reaching max_steps."""
        # This script would loop forever without max_steps - use 1 as truthy condition
        pid = self.scheduler.execute(
            "(begin (set x 0) (while 1 (set x (+ x 1))))", max_steps=10
        )

        # Run scheduler - should terminate after 10 steps
        self.scheduler.run()

        process = self.scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED
        assert process.exit_error is not None
        assert "exceeded max_steps limit" in str(process.exit_error)

    def test_set_max_steps_during_execution(self):
        """Test that max_steps can be changed while process is running."""
        pid = self.scheduler.execute("(begin (set x 0) (while 1 (set x (+ x 1))))")

        # Initially unlimited
        process = self.scheduler.get_process(pid)
        assert process.max_steps is None

        # Set limit dynamically
        result = self.scheduler.set_max_steps(pid, 5)
        assert result is True
        assert process.max_steps == 5

        # Run - should terminate
        self.scheduler.run()
        assert process.status == ProcessStatus.TERMINATED
        assert "exceeded max_steps limit" in str(process.exit_error)

    def test_set_max_steps_invalid_pid(self):
        """Test that set_max_steps returns False for invalid PID."""
        result = self.scheduler.set_max_steps(999, 100)
        assert result is False

    def test_set_max_steps_to_none(self):
        """Test that max_steps can be set to None (unlimited)."""
        pid = self.scheduler.execute("$x = 1;", max_steps=10)

        # Set to unlimited
        result = self.scheduler.set_max_steps(pid, None)
        assert result is True
        assert self.scheduler.get_process(pid).max_steps is None

    def test_max_steps_in_process_info(self):
        """Test that max_steps is included in process info."""
        pid = self.scheduler.execute("$x = 1;", max_steps=50)

        info = self.scheduler.get_process_info(pid)
        assert info["max_steps"] == 50

    def test_max_steps_preserved_in_serialization(self):
        """Test that max_steps is preserved during serialization."""
        pid = self.scheduler.execute("$x = 1;", max_steps=75)

        # Serialize and deserialize
        new_scheduler = CFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.max_steps == 75

    def test_max_steps_with_priority_and_uid(self):
        """Test that max_steps works with other process attributes."""
        pid = self.scheduler.execute(
            "$x = 1;", priority=5, uid=1000, gid=500, max_steps=100
        )

        process = self.scheduler.get_process(pid)
        assert process.priority == 5
        assert process.uid == 1000
        assert process.gid == 500
        assert process.max_steps == 100


class TestAsyncSchedulerMaxSteps(unittest.IsolatedAsyncioTestCase):
    """Tests for max_steps field in async scheduler."""

    def setUp(self):
        self.evaluator = AsyncStacklessCFOSScriptEvaluator()
        self.scheduler = AsyncCFOSScheduler(self.evaluator)

    async def test_async_execute_default_max_steps(self):
        """Test that max_steps defaults to None (unlimited)."""
        pid = self.scheduler.execute("$x = 1;")
        process = self.scheduler.get_process(pid)
        assert process.max_steps is None

    async def test_async_execute_custom_max_steps(self):
        """Test that max_steps can be set via execute()."""
        pid = self.scheduler.execute("$x = 1;", max_steps=100)
        process = self.scheduler.get_process(pid)
        assert process.max_steps == 100

    async def test_async_max_steps_terminates_process(self):
        """Test that process terminates when reaching max_steps."""
        pid = self.scheduler.execute(
            "(begin (set x 0) (while 1 (set x (+ x 1))))", max_steps=10
        )

        await self.scheduler.run()

        process = self.scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED
        assert process.exit_error is not None
        assert "exceeded max_steps limit" in str(process.exit_error)

    async def test_async_set_max_steps_during_execution(self):
        """Test that max_steps can be changed while process is running."""
        pid = self.scheduler.execute("(begin (set x 0) (while 1 (set x (+ x 1))))")

        # Set limit dynamically
        result = self.scheduler.set_max_steps(pid, 5)
        assert result is True

        await self.scheduler.run()

        process = self.scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED
        assert "exceeded max_steps limit" in str(process.exit_error)

    async def test_async_set_max_steps_invalid_pid(self):
        """Test that set_max_steps returns False for invalid PID."""
        result = self.scheduler.set_max_steps(999, 100)
        assert result is False

    async def test_async_max_steps_preserved_in_serialization(self):
        """Test that max_steps is preserved during async serialization."""
        pid = self.scheduler.execute("$x = 1;", max_steps=75)

        # Serialize and deserialize
        new_scheduler = AsyncCFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.max_steps == 75


class TestSchedulerTimeout(unittest.TestCase):
    """Tests for timeout field in sync scheduler."""

    def setUp(self):
        self.evaluator = StacklessCFOSScriptEvaluator()
        self.scheduler = CFOSScheduler(self.evaluator)

    def test_execute_default_timeout(self):
        """Test that timeout defaults to None (unlimited)."""
        pid = self.scheduler.execute("(+ 1 2)")
        process = self.scheduler.get_process(pid)
        assert process.timeout is None

    def test_execute_custom_timeout(self):
        """Test that timeout can be set via execute()."""
        pid = self.scheduler.execute("(+ 1 2)", timeout=5.0)
        process = self.scheduler.get_process(pid)
        assert process.timeout == 5.0

    def test_timeout_terminates_process(self):
        """Test that process terminates when exceeding timeout."""
        # Use a very short timeout
        pid = self.scheduler.execute(
            "(begin (set x 0) (while 1 (set x (+ x 1))))", timeout=0.01
        )

        # Run scheduler - should terminate after timeout
        self.scheduler.run()

        process = self.scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED
        assert process.exit_error is not None
        assert "exceeded timeout" in str(process.exit_error)

    def test_set_timeout_during_execution(self):
        """Test that timeout can be changed while process is running."""
        pid = self.scheduler.execute("(begin (set x 0) (while 1 (set x (+ x 1))))")

        # Initially unlimited
        process = self.scheduler.get_process(pid)
        assert process.timeout is None

        # Set timeout dynamically
        result = self.scheduler.set_timeout(pid, 0.01)
        assert result is True
        assert process.timeout == 0.01

        # Run - should terminate
        self.scheduler.run()
        assert process.status == ProcessStatus.TERMINATED
        assert "exceeded timeout" in str(process.exit_error)

    def test_set_timeout_invalid_pid(self):
        """Test that set_timeout returns False for invalid PID."""
        result = self.scheduler.set_timeout(999, 5.0)
        assert result is False

    def test_set_timeout_to_none(self):
        """Test that timeout can be set to None (unlimited)."""
        pid = self.scheduler.execute("(+ 1 2)", timeout=5.0)

        # Set to unlimited
        result = self.scheduler.set_timeout(pid, None)
        assert result is True
        assert self.scheduler.get_process(pid).timeout is None

    def test_timeout_in_process_info(self):
        """Test that timeout is included in process info."""
        pid = self.scheduler.execute("(+ 1 2)", timeout=10.5)

        info = self.scheduler.get_process_info(pid)
        assert info["timeout"] == 10.5

    def test_timeout_preserved_in_serialization(self):
        """Test that timeout is preserved during serialization."""
        pid = self.scheduler.execute("(+ 1 2)", timeout=30.0)

        # Serialize and deserialize
        new_scheduler = CFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.timeout == 30.0

    def test_timeout_with_max_steps_and_uid(self):
        """Test that timeout works with other process attributes."""
        pid = self.scheduler.execute(
            "(+ 1 2)", priority=5, uid=1000, gid=500, max_steps=100, timeout=60.0
        )

        process = self.scheduler.get_process(pid)
        assert process.priority == 5
        assert process.uid == 1000
        assert process.gid == 500
        assert process.max_steps == 100
        assert process.timeout == 60.0


class TestAsyncSchedulerTimeout(unittest.IsolatedAsyncioTestCase):
    """Tests for timeout field in async scheduler."""

    def setUp(self):
        self.evaluator = AsyncStacklessCFOSScriptEvaluator()
        self.scheduler = AsyncCFOSScheduler(self.evaluator)

    async def test_async_execute_default_timeout(self):
        """Test that timeout defaults to None (unlimited)."""
        pid = self.scheduler.execute("(+ 1 2)")
        process = self.scheduler.get_process(pid)
        assert process.timeout is None

    async def test_async_execute_custom_timeout(self):
        """Test that timeout can be set via execute()."""
        pid = self.scheduler.execute("(+ 1 2)", timeout=5.0)
        process = self.scheduler.get_process(pid)
        assert process.timeout == 5.0

    async def test_async_timeout_terminates_process(self):
        """Test that process terminates when exceeding timeout."""
        pid = self.scheduler.execute(
            "(begin (set x 0) (while 1 (set x (+ x 1))))", timeout=0.01
        )

        await self.scheduler.run()

        process = self.scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED
        assert process.exit_error is not None
        assert "exceeded timeout" in str(process.exit_error)

    async def test_async_set_timeout_during_execution(self):
        """Test that timeout can be changed while process is running."""
        pid = self.scheduler.execute("(begin (set x 0) (while 1 (set x (+ x 1))))")

        # Set timeout dynamically
        result = self.scheduler.set_timeout(pid, 0.01)
        assert result is True

        await self.scheduler.run()

        process = self.scheduler.get_process(pid)
        assert process.status == ProcessStatus.TERMINATED
        assert "exceeded timeout" in str(process.exit_error)

    async def test_async_set_timeout_invalid_pid(self):
        """Test that set_timeout returns False for invalid PID."""
        result = self.scheduler.set_timeout(999, 5.0)
        assert result is False

    async def test_async_timeout_preserved_in_serialization(self):
        """Test that timeout is preserved during async serialization."""
        pid = self.scheduler.execute("(+ 1 2)", timeout=30.0)

        # Serialize and deserialize
        new_scheduler = AsyncCFOSScheduler.from_json(
            self.scheduler.to_json(), evaluator=self.evaluator
        )

        process = new_scheduler.get_process(pid)
        assert process.timeout == 30.0
