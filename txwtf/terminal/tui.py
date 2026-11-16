import asyncio

try:
    import urwid
except ImportError as exc:  # pragma: no cover - exercised without the extra
    raise ImportError(
        "The txwtf terminal UI needs the 'urwid' package. Install it with "
        "pip install 'txwtf[tui]' (or poetry install --extras tui)."
    ) from exc
from urwid import (
    BigText,
    Padding,
    Filler,
    Pile,
    BoxAdapter,
    ListBox,
    SimpleListWalker,
    Text,
    Edit,
    Button,
    GridFlow,
    Frame,
    Overlay,
    AttrMap,
    Divider,
    LineBox,
)
from decimal import Decimal

import httpx

import txwtf
from txwtf.client import TxwtfClient
import logging


class LogCaptureHandler(logging.Handler):
    def __init__(self, log_list):
        super().__init__()
        self.log_list = log_list

    def emit(self, record):
        msg = self.format(record)
        self.log_list.append(Text(msg))


class TUIApp:
    def __init__(self):
        self.client = TxwtfClient("http://localhost:8086")  # Adjust URL as needed
        self.async_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.async_loop)
        self.urwid_loop = urwid.AsyncioEventLoop(loop=self.async_loop)
        self.username = None
        self.acc_id = None
        self.user_data = None
        self.palette = [
            ("banner", "black", "light gray"),
            ("streak", "black", "dark magenta"),
            ("bg", "black", "dark blue"),
            ("revers", "light gray", "black"),
            ("button", "black", "light gray"),
            ("button select", "white", "dark blue"),
        ]
        self.screens = {}
        self.main_widget = urwid.Frame(urwid.Filler(urwid.Text("Loading..."), "top"))
        self.overlay = None
        self.switch_screen("login")
        self.main_loop = urwid.MainLoop(
            self.main_widget, palette=self.palette, event_loop=self.urwid_loop
        )
        self.main_loop.set_alarm_in(0.1, self.refresh_callback)
        # Setup logging
        self.log_walker = SimpleListWalker([])
        self.logger = logging.getLogger()
        # remove stream handlers that mess up the console
        for handler in self.logger.handlers[:]:
            if isinstance(handler, logging.StreamHandler):
                self.logger.removeHandler(handler)
        handler = LogCaptureHandler(self.log_walker)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        handler.setFormatter(formatter)
        self.logger.addHandler(handler)
        # Current group for sub-screens
        self.current_group = None
        self.pending_switch = None

    def refresh_callback(self, loop, data):
        loop.draw_screen()
        loop.set_alarm_in(0.1, self.refresh_callback)

    def switch_screen(self, name, **kwargs):
        if name not in self.screens or kwargs:
            if name == "login":
                self.screens[name] = self.login_screen()
            elif name == "main":
                self.screens[name] = self.main_screen()
            elif name == "profile":
                self.screens[name] = self.profile_screen()
            elif name == "bank":
                self.screens[name] = self.bank_screen()
            elif name == "transfer":
                self.screens[name] = self.transfer_screen()
            elif name == "ledger":
                self.screens[name] = self.ledger_screen()
            elif name == "orders":
                self.screens[name] = self.orders_screen()
            elif name == "log":
                self.screens[name] = self.log_screen()
            elif name == "groups":
                self.screens[name] = self.groups_screen()
            elif name == "group_users":
                self.current_group = kwargs.get("group")
                self.screens[name] = self.group_users_screen()
            elif name == "permissions":
                self.current_group = kwargs.get("group")
                self.screens[name] = self.permissions_screen()
            elif name == "auth":
                self.screens[name] = self.auth_screen()
        self.main_widget.body = self.screens[name]

    def show_error(self, msg):
        ok_button = AttrMap(
            Button("OK", on_press=self.close_error), "button", focus_map="button select"
        )
        body = urwid.Pile([urwid.Text(msg, align="center"), urwid.Divider(), ok_button])
        dialog = urwid.LineBox(body, title="Error")
        dialog = urwid.Filler(dialog, valign="middle", height=10)
        dialog = urwid.Padding(dialog, align="center", width=40)
        self.overlay = urwid.Overlay(
            dialog,
            self.main_widget,
            align="center",
            width=("relative", 80),
            valign="middle",
            height=("relative", 80),
        )
        self.main_loop.widget = self.overlay

    def close_error(self, button):
        self.main_loop.widget = self.main_widget
        self.overlay = None
        if self.pending_switch:
            self.switch_screen(self.pending_switch)
            self.pending_switch = None

    def handle_http_error(self, e):
        msg = e.response.json().get("detail", str(e))
        self.logger.error(msg)
        self.show_error(msg)
        if e.response.status_code == 401:
            self.pending_switch = "login"
        return msg

    def login_screen(self):
        big_text = BigText("TX.WTF", urwid.font.Thin6x6Font())
        big_text = AttrMap(Padding(big_text, align="center", width="clip"), "banner")
        version = AttrMap(Text(f"v{txwtf.__version__}", align="center"), "streak")
        self.username_edit = Edit("Username: ")
        self.password_edit = Edit("Password: ", mask="*")
        login_button = AttrMap(
            Button("Login", on_press=self.on_login), "button", focus_map="button select"
        )
        register_button = AttrMap(
            Button("Register", on_press=self.on_register),
            "button",
            focus_map="button select",
        )
        quit_button = AttrMap(
            Button("Quit", on_press=self.on_quit), "button", focus_map="button select"
        )
        buttons = GridFlow(
            [login_button, register_button, quit_button], 15, 1, 1, "center"
        )
        pile = Pile(
            [
                big_text,
                version,
                Divider(),
                self.username_edit,
                self.password_edit,
                Divider(),
                buttons,
            ]
        )
        return Filler(pile, "middle")

    def on_quit(self, button):
        raise urwid.ExitMainLoop()

    def on_login(self, button):
        username = self.username_edit.edit_text
        password = self.password_edit.edit_text
        asyncio.create_task(self.perform_login(username, password))

    async def perform_login(self, username, password):
        try:
            login_resp = await self.client.user.login(username, password)
            if login_resp.get("two_factor_required"):
                # Emailed second factor (#16): the TUI has no code prompt yet.
                self.show_error(
                    "This account requires an emailed sign-in code, which the "
                    "terminal client does not support yet. Sign in from the "
                    "web app, or disable the emailed code in Settings > Email."
                )
                return
            self.client.set_token(login_resp["token"])
            self.username = username
            self.acc_id = await self.client.bank.account(username)
            self.user_data = await self.client.user.get_self()
            self.switch_screen("main")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def on_register(self, button):
        # For registration, show a dialog with more fields
        self.name_edit = Edit("Name: ")
        self.email_edit = Edit("Email: ")
        self.reg_username_edit = Edit("Username: ")
        self.reg_password_edit = Edit("Password: ", mask="*")
        self.reg_verify_password_edit = Edit("Verify Password: ", mask="*")
        submit_button = AttrMap(
            Button("Submit", on_press=self.on_submit_register),
            "button",
            focus_map="button select",
        )
        cancel_button = AttrMap(
            Button("Cancel", on_press=self.close_error),
            "button",
            focus_map="button select",
        )
        buttons = GridFlow([submit_button, cancel_button], 15, 1, 1, "center")
        pile = Pile(
            [
                self.reg_username_edit,
                self.reg_password_edit,
                self.reg_verify_password_edit,
                self.name_edit,
                self.email_edit,
                Divider(),
                buttons,
            ]
        )
        dialog = urwid.LineBox(pile, title="Register")
        dialog = urwid.Filler(dialog, valign="middle", height=15)
        dialog = urwid.Padding(dialog, align="center", width=50)
        self.overlay = urwid.Overlay(
            dialog,
            self.main_widget,
            align="center",
            width=("relative", 80),
            valign="middle",
            height=("relative", 80),
        )
        self.main_loop.widget = self.overlay

    def on_submit_register(self, button):
        username = self.reg_username_edit.edit_text
        password = self.reg_password_edit.edit_text
        verify_password = self.reg_verify_password_edit.edit_text
        name = self.name_edit.edit_text
        email = self.email_edit.edit_text
        asyncio.create_task(
            self.perform_register(username, password, verify_password, name, email)
        )

    async def perform_register(self, username, password, verify_password, name, email):
        try:
            await self.client.user.register(
                username, password, verify_password, name, email
            )
            self.close_error(None)
            self.show_error("Registration successful. Please login.")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def main_screen(self):
        buttons = [
            AttrMap(
                Button("Profile", on_press=lambda b: self.switch_screen("profile")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Bank Balances", on_press=lambda b: self.switch_screen("bank")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Transfer", on_press=lambda b: self.switch_screen("transfer")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Ledger", on_press=lambda b: self.switch_screen("ledger")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Orders", on_press=lambda b: self.switch_screen("orders")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Groups", on_press=lambda b: self.switch_screen("groups")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Auth", on_press=lambda b: self.switch_screen("auth")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Terminal Log", on_press=lambda b: self.switch_screen("log")),
                "button",
                focus_map="button select",
            ),
            AttrMap(
                Button("Logout", on_press=self.on_logout),
                "button",
                focus_map="button select",
            ),
        ]
        pile = Pile(buttons)
        return Filler(pile, "middle")

    def on_logout(self, button):
        asyncio.create_task(self.perform_logout())

    async def perform_logout(self):
        try:
            await self.client.user.logout()
            self.token = None
            self.switch_screen("login")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def profile_screen(self):
        text = Text(
            f"Username: {self.user_data.get('username', '')}\nName: {self.user_data.get('name', '')}\nEmail: {self.user_data.get('email', '')}"
        )
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        pile = Pile([text, Divider(), back_button])
        return Filler(pile, "middle")

    def bank_screen(self):
        self.bank_walker = SimpleListWalker([Text("Loading...")])
        self.bank_listbox = ListBox(self.bank_walker)
        asyncio.create_task(self.load_bank())
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        pile = Pile([BoxAdapter(self.bank_listbox, height=10), Divider(), back_button])
        return Filler(pile, "top")

    async def load_bank(self):
        try:
            currencies = await self.client.bank.currencies()
            balances = []
            for cur in currencies:
                bal = await self.client.bank.balance(self.acc_id, cur)
                balances.append(Text(f"{cur}: {bal}"))
            self.bank_walker[:] = balances
        except httpx.HTTPStatusError as e:
            msg = self.handle_http_error(e)
            self.bank_walker[:] = [Text(f"Error: {msg}")]
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))
            self.bank_walker[:] = [Text(f"Error: {str(e)}")]

    def transfer_screen(self):
        self.to_edit = Edit("To account name: ")
        self.currency_edit = Edit("Currency: ")
        self.amount_edit = Edit("Amount: ")
        transfer_button = AttrMap(
            Button("Transfer", on_press=self.on_transfer),
            "button",
            focus_map="button select",
        )
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        pile = Pile(
            [
                self.to_edit,
                self.currency_edit,
                self.amount_edit,
                Divider(),
                transfer_button,
                back_button,
            ]
        )
        return Filler(pile, "middle")

    def on_transfer(self, button):
        to_name = self.to_edit.edit_text
        currency = self.currency_edit.edit_text
        amount_str = self.amount_edit.edit_text
        asyncio.create_task(self.perform_transfer(to_name, currency, amount_str))

    async def perform_transfer(self, to_name, currency, amount_str):
        try:
            to_id = await self.client.bank.account(to_name)
            amount = Decimal(amount_str)
            await self.client.bank.transfer(self.acc_id, to_id, amount, currency)
            self.show_error("Transfer successful")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def ledger_screen(self):
        self.ledger_walker = SimpleListWalker([Text("Loading...")])
        self.ledger_listbox = ListBox(self.ledger_walker)
        asyncio.create_task(self.load_ledger())
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        pile = Pile(
            [BoxAdapter(self.ledger_listbox, height=15), Divider(), back_button]
        )
        return Filler(pile, "top")

    async def load_ledger(self):
        try:
            ledger = await self.client.bank.ledger(self.acc_id)
            items = [
                AttrMap(
                    Text(
                        f"{entry['timestamp']} {entry['amount']} {entry['currency_symbol']} {'Credit' if entry['is_credit'] else 'Debit'}"
                    ),
                    None,
                    focus_map="revers",
                )
                for entry in ledger
            ]
            self.ledger_walker[:] = items
        except httpx.HTTPStatusError as e:
            msg = self.handle_http_error(e)
            self.ledger_walker[:] = [Text(f"Error: {msg}")]
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))
            self.ledger_walker[:] = [Text(f"Error: {str(e)}")]

    def orders_screen(self):
        self.filter_edit = Edit("Filter currency: ")
        self.orders_walker = SimpleListWalker([Text("Loading...")])
        self.orders_listbox = ListBox(self.orders_walker)
        asyncio.create_task(self.load_orders())
        apply_filter_button = AttrMap(
            Button("Apply Filter", on_press=self.on_apply_filter),
            "button",
            focus_map="button select",
        )
        toggle_sort_button = AttrMap(
            Button("Toggle Sort", on_press=self.on_toggle_sort),
            "button",
            focus_map="button select",
        )
        cancel_button = AttrMap(
            Button("Cancel Selected", on_press=self.on_cancel_order),
            "button",
            focus_map="button select",
        )
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        buttons = GridFlow(
            [apply_filter_button, toggle_sort_button, cancel_button, back_button],
            20,
            1,
            1,
            "left",
        )
        pile = Pile(
            [self.filter_edit, BoxAdapter(self.orders_listbox, height=15), buttons]
        )
        self.sort_desc = True
        self.currency = None
        return Filler(pile, "top")

    def on_apply_filter(self, button):
        self.currency = self.filter_edit.edit_text or None
        asyncio.create_task(self.load_orders())

    def on_toggle_sort(self, button):
        self.sort_desc = not self.sort_desc
        asyncio.create_task(self.load_orders())

    def on_cancel_order(self, button):
        focus_widget, pos = self.orders_listbox.get_focus()
        if focus_widget:
            # Get order id from text
            text = focus_widget.original_widget.text
            order_id = int(text.split()[0])
            asyncio.create_task(self.perform_cancel_order(order_id))

    async def perform_cancel_order(self, order_id):
        try:
            await self.client.market.cancel_limit_order(order_id)
            await self.load_orders()
            self.show_error("Order cancelled")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    async def load_orders(self):
        try:
            orders = await self.client.market.list_orders(self.acc_id, self.currency)
            orders.sort(key=lambda o: o["create_timestamp"], reverse=self.sort_desc)
            items = [
                AttrMap(
                    Text(
                        f"{o['id']} {o['amount']} {o['currency_symbol']} for {o['exchange_amount']} {o['exchange_currency_symbol']}"
                    ),
                    None,
                    focus_map="revers",
                )
                for o in orders
            ]
            self.orders_walker[:] = items
        except httpx.HTTPStatusError as e:
            msg = self.handle_http_error(e)
            self.orders_walker[:] = [Text(f"Error: {msg}")]
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))
            self.orders_walker[:] = [Text(f"Error: {str(e)}")]

    def log_screen(self):
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        log_listbox = ListBox(self.log_walker)
        pile = Pile([BoxAdapter(log_listbox, height=20), Divider(), back_button])
        return Filler(pile, "top")

    def groups_screen(self):
        self.groups_walker = SimpleListWalker([Text("Loading...")])
        self.groups_listbox = ListBox(self.groups_walker)
        asyncio.create_task(self.load_groups())
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        pile = Pile(
            [BoxAdapter(self.groups_listbox, height=15), Divider(), back_button]
        )
        return Filler(pile, "top")

    async def load_groups(self):
        try:
            groups = await self.client.group.all()
            items = [
                AttrMap(
                    Button(
                        f"{g['name']}: {g['desc']}",
                        on_press=self.on_select_group,
                        user_data=g,
                    ),
                    "button",
                    focus_map="button select",
                )
                for g in groups
            ]
            self.groups_walker[:] = items
        except httpx.HTTPStatusError as e:
            msg = self.handle_http_error(e)
            self.groups_walker[:] = [Text(f"Error: {msg}")]
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))
            self.groups_walker[:] = [Text(f"Error: {str(e)}")]

    def on_select_group(self, button):
        group = button.user_data
        self.switch_screen("group_users", group=group)

    def group_users_screen(self):
        self.group_users_walker = SimpleListWalker([Text("Loading...")])
        self.group_users_listbox = ListBox(self.group_users_walker)
        asyncio.create_task(self.load_group_users())
        self.add_user_edit = Edit("Add user ID: ")
        add_button = AttrMap(
            Button("Add User", on_press=self.on_add_user_to_group),
            "button",
            focus_map="button select",
        )
        remove_button = AttrMap(
            Button("Remove Selected", on_press=self.on_remove_user_from_group),
            "button",
            focus_map="button select",
        )
        perms_button = AttrMap(
            Button("Permissions", on_press=self.on_view_permissions),
            "button",
            focus_map="button select",
        )
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("groups")),
            "button",
            focus_map="button select",
        )
        buttons = GridFlow(
            [add_button, remove_button, perms_button, back_button], 20, 1, 1, "left"
        )
        pile = Pile(
            [
                Text(f"Users in {self.current_group['name']}"),
                BoxAdapter(self.group_users_listbox, height=10),
                self.add_user_edit,
                buttons,
            ]
        )
        return Filler(pile, "top")

    async def load_group_users(self):
        try:
            users = await self.client.group.get_users(self.current_group["id"])
            items = [
                AttrMap(Text(f"{u['id']}: {u['username']}"), None, focus_map="revers")
                for u in users
            ]
            self.group_users_walker[:] = items
        except httpx.HTTPStatusError as e:
            msg = self.handle_http_error(e)
            self.group_users_walker[:] = [Text(f"Error: {msg}")]
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))
            self.group_users_walker[:] = [Text(f"Error: {str(e)}")]

    def on_add_user_to_group(self, button):
        user_id = int(self.add_user_edit.edit_text)
        asyncio.create_task(self.perform_add_user_to_group(user_id))

    async def perform_add_user_to_group(self, user_id):
        try:
            await self.client.group.add_user(self.current_group["id"], user_id)
            await self.load_group_users()
            self.show_error("User added")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def on_remove_user_from_group(self, button):
        focus_widget, pos = self.group_users_listbox.get_focus()
        if focus_widget:
            text = focus_widget.original_widget.text
            user_id = int(text.split(":")[0])
            asyncio.create_task(self.perform_remove_user_from_group(user_id))

    async def perform_remove_user_from_group(self, user_id):
        try:
            await self.client.group.remove_user(self.current_group["id"], user_id)
            await self.load_group_users()
            self.show_error("User removed")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def on_view_permissions(self, button):
        self.switch_screen("permissions", group=self.current_group)

    def permissions_screen(self):
        self.perms_walker = SimpleListWalker([Text("Loading...")])
        self.perms_listbox = ListBox(self.perms_walker)
        asyncio.create_task(self.load_permissions())
        self.add_perm_edit = Edit("Add permission code: ")
        add_perm_button = AttrMap(
            Button("Add Permission", on_press=self.on_add_permission),
            "button",
            focus_map="button select",
        )
        remove_perm_button = AttrMap(
            Button("Remove Selected", on_press=self.on_remove_permission),
            "button",
            focus_map="button select",
        )
        back_button = AttrMap(
            Button(
                "Back",
                on_press=lambda b: self.switch_screen(
                    "group_users", group=self.current_group
                ),
            ),
            "button",
            focus_map="button select",
        )
        buttons = GridFlow(
            [add_perm_button, remove_perm_button, back_button], 20, 1, 1, "left"
        )
        pile = Pile(
            [
                Text(f"Permissions for {self.current_group['name']}"),
                BoxAdapter(self.perms_listbox, height=10),
                self.add_perm_edit,
                buttons,
            ]
        )
        return Filler(pile, "top")

    async def load_permissions(self):
        try:
            perms = await self.client.group.get_permissions(self.current_group["id"])
            items = [
                AttrMap(Text(f"{p['code']}: {p['desc']}"), None, focus_map="revers")
                for p in perms
            ]
            self.perms_walker[:] = items
        except httpx.HTTPStatusError as e:
            msg = self.handle_http_error(e)
            self.perms_walker[:] = [Text(f"Error: {msg}")]
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))
            self.perms_walker[:] = [Text(f"Error: {str(e)}")]

    def on_add_permission(self, button):
        perm_code = int(self.add_perm_edit.edit_text)
        asyncio.create_task(self.perform_add_permission(perm_code))

    async def perform_add_permission(self, perm_code):
        try:
            await self.client.group.add_permission(
                self.current_group["id"], [perm_code]
            )
            await self.load_permissions()
            self.show_error("Permission added")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def on_remove_permission(self, button):
        focus_widget, pos = self.perms_listbox.get_focus()
        if focus_widget:
            text = focus_widget.original_widget.text
            perm_code = int(text.split(":")[0])
            asyncio.create_task(self.perform_remove_permission(perm_code))

    async def perform_remove_permission(self, perm_code):
        try:
            await self.client.group.remove_permission(
                self.current_group["id"], [perm_code]
            )
            await self.load_permissions()
            self.show_error("Permission removed")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def auth_screen(self):
        self.auth_walker = SimpleListWalker([Text("Loading...")])
        self.auth_listbox = ListBox(self.auth_walker)
        asyncio.create_task(self.load_auth_sessions())
        back_button = AttrMap(
            Button("Back", on_press=lambda b: self.switch_screen("main")),
            "button",
            focus_map="button select",
        )
        buttons = GridFlow([back_button], 20, 1, 1, "left")
        pile = Pile(
            [
                Text("Authorized Sessions"),
                Text("Use arrow keys to select a session and hit enter to deactivate"),
                BoxAdapter(self.auth_listbox, height=15),
                buttons,
            ]
        )
        return Filler(pile, "top")

    async def load_auth_sessions(self):
        try:
            sessions = await self.client.auth.sessions(verified_only=False)
            items = [
                AttrMap(
                    Button(
                        f"{s.get('uuid', 'N/A')} {s.get('remote_addr', 'N/A')} {s.get('user_agent', 'N/A')} {s.get('created_time', 'N/A')} {s.get('expires_time', 'N/A')} {s.get('active', 'N/A')}",
                        on_press=self.on_confirm_deactivate_session,
                        user_data=s,
                    ),
                    "button",
                    focus_map="button select",
                )
                for s in sessions
            ]
            self.auth_walker[:] = items
        except httpx.HTTPStatusError as e:
            msg = self.handle_http_error(e)
            self.auth_walker[:] = [Text(f"Error: {msg}")]
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))
            self.auth_walker[:] = [Text(f"Error: {str(e)}")]

    def on_confirm_deactivate_session(self, button, session):
        session_uuid = session.get("uuid", "N/A")
        # Show modal
        yes_button = AttrMap(
            Button(
                "Yes",
                on_press=lambda b: asyncio.create_task(
                    self.perform_deactivate_session(session_uuid)
                ),
            ),
            "button",
            focus_map="button select",
        )
        no_button = AttrMap(
            Button("No", on_press=self.close_error), "button", focus_map="button select"
        )
        buttons = GridFlow([yes_button, no_button], 15, 1, 1, "center")
        body = urwid.Pile(
            [Text(f"Deactivate session {session_uuid}?"), Divider(), buttons]
        )
        dialog = urwid.LineBox(body, title="Confirm Deactivation")
        dialog = urwid.Filler(dialog, valign="middle", height=10)
        dialog = urwid.Padding(dialog, align="center", width=40)
        self.overlay = urwid.Overlay(
            dialog,
            self.main_widget,
            align="center",
            width=("relative", 80),
            valign="middle",
            height=("relative", 80),
        )
        self.main_loop.widget = self.overlay

    async def perform_deactivate_session(self, session_uuid):
        try:
            await self.client.auth.deactivate(session_uuid)
            self.close_error(None)
            await self.load_auth_sessions()
            self.show_error("Session deactivated")
        except httpx.HTTPStatusError as e:
            self.handle_http_error(e)
        except Exception as e:
            self.show_error(str(e))
            self.logger.error(str(e))

    def run(self):
        self.main_loop.run()


def launch():
    app = TUIApp()
    app.run()


if __name__ == "__main__":
    launch()
