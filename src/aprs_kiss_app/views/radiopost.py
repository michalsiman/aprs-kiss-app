"""RadioPost: e-mail by amateur radio over packet (AX.25 through the TNC).

The mailbox (inbox, outbox, sent), writing, one button that calls a gateway (sends the outbox, picks up the
mail), the account on this device, and this station as a gateway.
"""

from __future__ import annotations

import asyncio
import json

import flet as ft

from aprs_kiss_core import geotext, units
from aprs_kiss_core.config import Config
from aprs_kiss_core.radiopost import api, identity, message, setup
from aprs_kiss_core.radiopost.store import AccountFile, GatewayFile

from .. import radiopost_texts
from .base import View

FOLDERS = ("inbox", "outbox", "sent")
FOLDER_ICONS = {"inbox": ft.Icons.INBOX, "outbox": ft.Icons.OUTBOX, "sent": ft.Icons.SEND}
FOLDER_KEYS = {"inbox": "rp_in", "outbox": "rp_out", "sent": "rp_sent"}


def addresses(text: str) -> list[str]:
    return [a.strip() for a in text.replace(";", ",").replace("\n", ",").split(",") if a.strip()]


class RadioPostView(View):
    key = "radiopost"
    icon = ft.Icons.LOCAL_POST_OFFICE_OUTLINED
    selected_icon = ft.Icons.LOCAL_POST_OFFICE

    def r(self, key: str, **kwargs: object) -> str:
        return radiopost_texts.text(self.t.language, key, **kwargs)

    @property
    def rp(self):
        return self.engine.radiopost

    def build(self) -> ft.Control:
        r = self.r
        self.folder = "inbox"
        self._signature = None
        self.title = ft.Text(size=15, weight=ft.FontWeight.BOLD, expand=True, no_wrap=True,
                             overflow=ft.TextOverflow.ELLIPSIS)
        self.call_btn = ft.FilledButton(r("rp_call"), icon=ft.Icons.CELL_TOWER, on_click=lambda _e: self._call())
        compact = self.app.compact
        new_btn = (ft.IconButton(ft.Icons.EDIT, tooltip=r("rp_new"), on_click=lambda _e: self._compose())
                   if compact else ft.OutlinedButton(r("rp_new"), icon=ft.Icons.EDIT, on_click=lambda _e: self._compose()))
        header = ft.Container(
            ft.Row([ft.Icon(ft.Icons.LOCAL_POST_OFFICE, color=ft.Colors.PRIMARY), self.title, new_btn, self.call_btn,
                    ft.IconButton(ft.Icons.MANAGE_ACCOUNTS, tooltip=r("rp_setup"), on_click=lambda _e: self._account()),
                    ft.IconButton(ft.Icons.ROUTER, tooltip=r("rp_gateway"), on_click=lambda _e: self._gateway())],
                   spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=ft.Padding.only(left=12, right=4, top=4, bottom=4), border_radius=8,
            bgcolor=ft.Colors.SURFACE_CONTAINER)
        self.tabs = ft.Row(spacing=6, wrap=True)
        self.progress = ft.ProgressRing(width=16, height=16, stroke_width=2, visible=False)
        self.status_text = ft.Text(size=12, color=ft.Colors.ON_SURFACE_VARIANT, expand=True)
        status_row = ft.Row([self.progress, self.status_text,
                             ft.TextButton(r("rp_log"), icon=ft.Icons.RECEIPT_LONG, on_click=self._show_log)],
                            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)
        self.feed = ft.ListView(expand=True, spacing=6, padding=ft.Padding.all(12))
        return ft.Column([
            header,
            ft.Container(ft.Column([self.tabs, status_row], spacing=4, tight=True),
                         padding=ft.Padding.symmetric(horizontal=8)),
            ft.Container(self.feed, expand=True, border_radius=8, bgcolor=ft.Colors.SURFACE_CONTAINER_LOWEST),
        ], expand=True)

    def on_event(self, kind, data) -> None:
        if kind == "radiopost":
            self._signature = None

    # ── the list ──
    def refresh(self) -> None:
        if not self.built or self.rp is None:
            return
        st = self.rp.status()
        box = self.rp.mailbox
        entries = box.list(self.folder)
        counts = {f: len(box.list(f)) for f in FOLDERS}
        signature = (self.folder, tuple((e["id"], e.get("read"), e.get("error")) for e in entries),
                     tuple(counts.items()), json.dumps(st, sort_keys=True, default=str))
        if signature == self._signature:
            return
        self._signature = signature
        r = self.r
        self.title.value = f"RadioPost · {st['account']}" if st["account"] else "RadioPost"
        gateway_mode = self.engine.exclusive_mode == "radiopost"
        busy = bool(st["call"] and st["call"]["state"] != "done")
        self.call_btn.visible = not gateway_mode
        self.call_btn.text = r("rp_hang_up") if busy else r("rp_call")
        self.call_btn.icon = ft.Icons.CALL_END if busy else ft.Icons.CELL_TOWER
        self.progress.visible = busy
        self.tabs.controls = [self._tab(f, counts[f], st["unread"] if f == "inbox" else 0) for f in FOLDERS]
        self.status_text.value, error = self._status_text(st)
        self.status_text.color = ft.Colors.ERROR if error else ft.Colors.ON_SURFACE_VARIANT
        self.feed.controls = ([self._row(e) for e in entries] if entries
                              else [ft.Text(r("rp_empty"), color=ft.Colors.ON_SURFACE_VARIANT)])

    def _status_text(self, st) -> tuple[str, bool]:
        r = self.r
        call = st["call"]
        if self.engine.exclusive_mode == "radiopost":
            if not st["gateway"]:
                return r("rp_error", error=st["gateway_error"] or "?"), True
            text = r("rp_gateway_running", call=st["gateway"])
            if st["gateway_callers"]:
                text += " · " + r("rp_gateway_callers", callers=", ".join(st["gateway_callers"]))
            return text + " · " + r("rp_gateway_mode"), False
        if not st["ready"]:
            return r("rp_no_account"), False
        if call and call["state"] == "connecting":
            return r("rp_calling", remote=call["remote"]), False
        if call and call["state"] == "session":
            return r("rp_in_session", remote=call["remote"]), False
        last = st["last"]
        if last:
            text = r("rp_done", when=units.current.time_text(last["at"]), remote=last["gateway"],
                     received=last["received"], sent=last["sent"])
            if last.get("waiting"):
                text += " · " + r("rp_done_waiting", waiting=last["waiting"])
            if last.get("error"):
                text += " · " + str(last["error"])
            for notice in last.get("notices", []):
                text += f" · {notice}"
            return text, bool(last.get("error"))
        return r("rp_hint"), False

    def _tab(self, folder: str, count: int, unread: int) -> ft.Control:
        label = self.r(FOLDER_KEYS[folder]) + (f" ({unread}/{count})" if unread else f" ({count})" if count else "")
        return ft.Chip(label=ft.Text(label), leading=ft.Icon(FOLDER_ICONS[folder], size=18),
                       selected=folder == self.folder, show_checkmark=False,
                       on_click=lambda _e, f=folder: self._open_folder(f))

    def _open_folder(self, folder: str) -> None:
        self.folder = folder
        self._signature = None
        self.refresh()
        self.app.update_shown()

    def _row(self, e) -> ft.Control:
        incoming = self.folder == "inbox"
        unread = incoming and not e.get("read")
        who = e.get("from", "") if incoming else ", ".join(e.get("to", []) + e.get("cc", []))
        weight = ft.FontWeight.BOLD if unread else ft.FontWeight.NORMAL
        head = [ft.Text(who, size=13, weight=weight, expand=True, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS),
                ft.Text(units.current.date_time_text(e.get("date", 0)), size=11, color=ft.Colors.ON_SURFACE_VARIANT)]
        lines = [ft.Row(head, spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                 ft.Text(e.get("subject", ""), size=15, weight=weight, no_wrap=True,
                         overflow=ft.TextOverflow.ELLIPSIS)]
        if e.get("error"):
            lines.append(ft.Text(self.r("rp_failed", code=e["error"]), size=12, color=ft.Colors.ERROR))
        elif e.get("body_preview"):
            lines.append(ft.Text(" ".join(e["body_preview"].split())[:120], size=12,
                                 color=ft.Colors.ON_SURFACE_VARIANT, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS))
        return ft.Container(ft.Column(lines, spacing=2, tight=True),
                            padding=ft.Padding.symmetric(horizontal=12, vertical=8), border_radius=10,
                            bgcolor=ft.Colors.PRIMARY_CONTAINER if unread else ft.Colors.SURFACE_CONTAINER_HIGH,
                            on_click=lambda _e, i=e["id"], f=self.folder: self._open(f, i), ink=True)

    # ── reading ──
    def _open(self, folder: str, ident: str) -> None:
        r = self.r
        found = self.rp.mailbox.get(folder, ident)
        if found is None:
            return
        entry, m = found
        if folder == "inbox":
            self.rp.mailbox.mark_read(ident)
            self._signature = None
        meta = [f"{r('rp_from')}: {m.sender}", f"{self.t('to')}: {', '.join(m.to)}"]
        if m.cc:
            meta.append(f"Cc: {', '.join(m.cc)}")
        meta.append(units.current.date_time_text(m.date, year=True))
        if entry.get("via"):
            meta.append(f"via {entry['via']}")
        actions: list[ft.Control] = []
        if folder == "inbox":
            actions.append(ft.TextButton(r("rp_reply"), icon=ft.Icons.REPLY, on_click=lambda _e: self._reply(m)))
        actions += [ft.TextButton(r("rp_delete"), icon=ft.Icons.DELETE_OUTLINE,
                                  on_click=lambda _e: self._delete(folder, ident)),
                    ft.TextButton(r("rp_close"), on_click=lambda _e: self._close())]
        self.app.show_dialog(ft.AlertDialog(
            title=ft.Text(m.subject, selectable=True),
            content=ft.Column([ft.Text("\n".join(meta), size=12, color=ft.Colors.ON_SURFACE_VARIANT, selectable=True),
                               ft.Divider(height=1), ft.Text(m.body.rstrip(), size=14, selectable=True)],
                              tight=True, spacing=10, width=640, scroll=ft.ScrollMode.AUTO),
            actions=actions))
        self.refresh()
        self.app.update_shown()

    def _close(self) -> None:
        self.app.pop_dialog()
        self._signature = None
        self.refresh()
        self.app.update_shown()

    def _delete(self, folder: str, ident: str) -> None:
        self.rp.mailbox.delete(folder, ident)
        self._close()

    def _reply(self, m: message.Message) -> None:
        self.app.pop_dialog()
        subject = m.subject if m.subject.lower().startswith("re:") else f"Re: {m.subject}"
        quoted = "\n".join("> " + line for line in m.body.rstrip().splitlines())
        self._compose([m.sender], subject, f"\n\n{quoted}\n", reply_to=m.id)

    # ── writing ──
    def _compose(self, to: list[str] | None = None, subject: str = "", body: str = "",
                 reply_to: bytes | None = None) -> None:
        r = self.r
        a = self.rp.mailbox.account()
        if not a.ready:
            self._account()
            return
        to_f = ft.TextField(label=r("rp_to"), value=", ".join(to or []), autofocus=not to, width=600)
        cc_f = ft.TextField(label="Cc", width=600)
        subj_f = ft.TextField(label=r("rp_subject"), value=subject, width=600)
        body_f = ft.TextField(label=r("rp_body"), value=body, multiline=True, min_lines=8, max_lines=16, width=600,
                              autofocus=bool(to))
        error = ft.Text(color=ft.Colors.ERROR, visible=False)

        def queue(call_now: bool) -> None:
            recipients = addresses(to_f.value or "")
            if not recipients or not (subj_f.value or "").strip() or not (body_f.value or "").strip():
                error.value, error.visible = r("rp_missing"), True
                self.app.update_shown()
                return
            try:
                msg = message.Message.new(a.address, recipients, (subj_f.value or "").strip(), body_f.value or "",
                                          cc=addresses(cc_f.value or ""), reply_to=reply_to)
                self.rp.mailbox.compose(msg)
            except (ValueError, message.MessageError) as err:
                error.value, error.visible = str(err), True
                self.app.update_shown()
                return
            self.app.pop_dialog()
            self.folder = "outbox"
            self._signature = None
            self.refresh()
            self.app.update_shown()
            if call_now:
                self._call()
            else:
                self.app.toast(r("rp_queued"))

        self.app.show_dialog(ft.AlertDialog(
            title=ft.Text(r("rp_new")),
            content=ft.Column([to_f, cc_f, subj_f, body_f, error], tight=True, spacing=8, width=600,
                              scroll=ft.ScrollMode.AUTO),
            actions=[ft.TextButton(r("rp_cancel"), on_click=lambda _e: self.app.pop_dialog()),
                     ft.TextButton(r("rp_queued").split(":")[0], icon=ft.Icons.OUTBOX, on_click=lambda _e: queue(False)),
                     ft.FilledButton(r("rp_call"), icon=ft.Icons.CELL_TOWER, on_click=lambda _e: queue(True))]))

    # ── calling ──
    def _saved_gateways(self) -> list[dict]:
        try:
            saved = json.loads(self.engine.config.radiopost_gateways or "[]")
        except ValueError:
            saved = []
        return [g for g in saved if isinstance(g, dict) and g.get("call")]

    def _call(self) -> None:
        r = self.r
        st = self.rp.status()
        if st["call"] and st["call"]["state"] != "done":
            self.engine.radiopost_hang_up()
            return
        if not st["ready"]:
            self._account()
            return
        saved = self._saved_gateways()
        last = saved[0] if saved else {"call": "", "path": ""}
        call_f = ft.TextField(label=r("rp_gw_call"), value=last["call"], width=260, capitalization=ft.TextCapitalization.CHARACTERS)
        path_f = ft.TextField(label=r("rp_path"), value=last.get("path", ""), width=260)
        chips = ft.Row([ft.Chip(label=ft.Text(g["call"] + (f" via {g['path']}" if g.get("path") else "")),
                                on_click=lambda _e, g=g: (setattr(call_f, "value", g["call"]),
                                                          setattr(path_f, "value", g.get("path", "")),
                                                          self.app.update_shown()))
                        for g in saved[:6]], wrap=True, spacing=6)

        def go(_e=None) -> None:
            gw = (call_f.value or "").strip().upper()
            path = (path_f.value or "").strip().upper()
            if not gw:
                return
            try:
                self.engine.radiopost_call(gw, path)
            except Exception as err:  # noqa: BLE001 - refused (no TNC, transmitting off, bad callsign)
                self.app.toast(r("rp_error", error=str(err) or self.t("tx_refused")), error=True)
                return
            rest = [g for g in saved if g["call"] != gw]
            self.engine.config.radiopost_gateways = json.dumps([{"call": gw, "path": path}] + rest[:9])
            self.app.save_config_soon()
            self.app.pop_dialog()
            self._signature = None
            self.refresh()
            self.app.update_shown()

        self.app.show_dialog(ft.AlertDialog(
            title=ft.Text(r("rp_call")),
            content=ft.Column([chips, call_f, path_f], tight=True, spacing=8, width=420),
            actions=[ft.TextButton(r("rp_cancel"), on_click=lambda _e: self.app.pop_dialog()),
                     ft.FilledButton(r("rp_call_now"), icon=ft.Icons.CELL_TOWER, on_click=go)]))

    def _show_log(self, _e=None) -> None:
        lines = self.rp.log or [self.r("rp_no_log")]
        self.app.show_dialog(ft.AlertDialog(
            title=ft.Text(self.r("rp_log")),
            content=ft.Container(ft.ListView([ft.Text(line, size=12, font_family="monospace", selectable=True)
                                              for line in lines], spacing=0), width=620, height=420),
            actions=[ft.TextButton(self.r("rp_close"), on_click=lambda _e: self.app.pop_dialog())]))

    # ── the account ──
    async def _work(self, fn, *args, **kwargs):
        self.app.toast(self.r("rp_working"), seconds=2)
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except (api.ApiError, ValueError, OSError, identity.IdentityError) as err:
            self.app.toast(self.r("rp_error", error=str(err)), error=True, seconds=8)
            return None

    def _account(self) -> None:
        r = self.r
        box = self.rp.mailbox
        a: AccountFile = box.account()
        intro = ft.Text(r("rp_account_intro"), size=13)
        if a.ready:
            def forget(_e) -> None:
                self.app.pop_dialog()
                self._confirm_forget()

            self.app.show_dialog(ft.AlertDialog(
                title=ft.Text(r("rp_account_title")),
                content=ft.Column([intro, ft.Text(r("rp_ready", address=a.address, operator=a.operator),
                                                  weight=ft.FontWeight.BOLD)], tight=True, spacing=10, width=520),
                actions=[ft.TextButton(r("rp_forget"), icon=ft.Icons.DELETE_OUTLINE, on_click=forget),
                         ft.TextButton(r("rp_close"), on_click=lambda _e: self.app.pop_dialog())]))
            return
        call = self.engine.config.callsign.split("-")[0].upper() if self.engine.config.callsign else ""
        address_f = ft.TextField(label=r("rp_address"), value=a.address or (f"{call.lower()}@radiopost.org" if call else ""),
                                 width=480)
        operator_f = ft.TextField(label=r("rp_operator"), value=a.operator or call, width=480,
                                  capitalization=ft.TextCapitalization.CHARACTERS)
        code_f = ft.TextField(label=r("rp_code"), width=480)
        url_f = ft.TextField(label=r("rp_base_url"), value=a.base_url, width=480)
        name_f = ft.TextField(label=r("rp_name"), width=480)
        contact_f = ft.TextField(label=r("rp_contact"), width=480)
        pending = ft.Text(r("rp_pending"), color=ft.Colors.PRIMARY, visible=bool(a.application))

        async def enroll(_e) -> None:
            done = await self._work(setup.enroll, box, address_f.value or "", operator_f.value or "",
                                    code_f.value or "", url_f.value or "")
            if done:
                self.app.pop_dialog()
                self.app.toast(r("rp_ready", address=done.address, operator=done.operator))
                self._signature = None
                self.refresh()
                self.app.update_shown()

        async def apply(_e) -> None:
            done = await self._work(setup.apply, box, address_f.value or "", operator_f.value or "",
                                    name_f.value or "", contact_f.value or "", url_f.value or "")
            if done:
                self.app.pop_dialog()
                self.app.toast(r("rp_ready", address=done.address, operator=done.operator) if done.ready
                               else r("rp_pending"))
                self._signature = None
                self.refresh()
                self.app.update_shown()

        async def check(_e) -> None:
            status = await self._work(setup.application_status, box)
            if status:
                self.app.toast({"pending": r("rp_pending"), "declined": r("rp_declined"),
                                "postcard": r("rp_postcard")}.get(status, r("rp_ready", address=a.address,
                                                                               operator=a.operator)))
                if status == "approved":
                    self.app.pop_dialog()
                    self._signature = None
                    self.refresh()
                    self.app.update_shown()

        self.app.show_dialog(ft.AlertDialog(
            title=ft.Text(r("rp_account_title")),
            content=ft.Column([
                intro, address_f, operator_f, url_f, pending,
                ft.Divider(height=1), code_f,
                ft.FilledButton(r("rp_enroll"), icon=ft.Icons.KEY, on_click=enroll),
                ft.Divider(height=1), ft.Text(r("rp_apply_hint"), size=12, color=ft.Colors.ON_SURFACE_VARIANT),
                name_f, contact_f,
                ft.Row([ft.OutlinedButton(r("rp_apply"), icon=ft.Icons.HOW_TO_REG, on_click=apply),
                        ft.TextButton(r("rp_check"), icon=ft.Icons.REFRESH, on_click=check, visible=bool(a.application))],
                       wrap=True),
            ], tight=True, spacing=8, width=500, scroll=ft.ScrollMode.AUTO),
            actions=[ft.TextButton(r("rp_close"), on_click=lambda _e: self.app.pop_dialog())]))

    def _confirm_forget(self) -> None:
        r = self.r

        def yes(_e) -> None:
            box = self.rp.mailbox
            box.save_account(AccountFile())
            self.app.pop_dialog()
            self._signature = None
            self.refresh()
            self.app.update_shown()

        self.app.show_dialog(ft.AlertDialog(
            title=ft.Text(r("rp_forget")), content=ft.Text(r("rp_forget_confirm"), width=480),
            actions=[ft.TextButton(r("rp_cancel"), on_click=lambda _e: self.app.pop_dialog()),
                     ft.FilledButton(r("rp_forget"), on_click=yes)]))

    # ── the gateway ──
    def _gateway(self) -> None:
        r = self.r
        conf = self.engine.config
        box = self.rp.mailbox
        g: GatewayFile = box.gateway()
        st = self.rp.status()
        me = (conf.callsign or "").split("-")[0].upper()
        ssid_f = ft.TextField(label=r("rp_gateway_ssid"), value=str(conf.radiopost_gateway_ssid), width=140,
                              keyboard_type=ft.KeyboardType.NUMBER)
        on_sw = ft.Switch(label=r("rp_gateway_on"), value=bool(conf.radiopost_gateway), width=460)
        grid = (geotext.position_to_locator(conf.latitude, conf.longitude)[:6]
                if conf.latitude is not None and conf.longitude is not None else "")
        grid_f = ft.TextField(label=r("rp_grid"), value=grid, width=140)
        place_f = ft.TextField(label=r("rp_place"), width=300)
        freq_f = ft.TextField(label=r("rp_freq"), width=160, hint_text="144.800")
        if st["gateway"]:
            state = r("rp_gateway_running", call=st["gateway"])
            if st["gateway_callers"]:
                state += " · " + r("rp_gateway_callers", callers=", ".join(st["gateway_callers"]))
        else:
            state = st["gateway_error"] or ""
        registered = r("rp_registered", call=g.callsign) if g.ready else r("rp_not_registered")

        def ssid() -> int:
            try:
                return max(0, min(15, int(ssid_f.value or "10")))
            except ValueError:
                return 10

        async def register(_e) -> None:
            try:
                hz = int(round(float((freq_f.value or "0").replace(",", ".")) * 1e6))
            except ValueError:
                hz = 0
            call = f"{me}-{ssid()}" if ssid() else me
            done = await self._work(setup.register_gateway, box, call, grid=grid_f.value or "",
                                    place=place_f.value or "", dial_hz=hz)
            if done:
                self.app.toast(r("rp_registered", call=done.callsign))
                await save(None)

        async def save(_e) -> None:
            new = Config.from_dict({**conf.to_dict(), "radiopost_gateway": bool(on_sw.value),
                                    "radiopost_gateway_ssid": ssid()}).validate()
            self.app.pop_dialog()
            await self.app.apply_config(new)
            self._signature = None
            self.refresh()
            self.app.update_shown()

        self.app.show_dialog(ft.AlertDialog(
            title=ft.Text(r("rp_gateway_title")),
            content=ft.Column([
                ft.Text(r("rp_gateway_intro"), size=13),
                ft.Text(registered, weight=ft.FontWeight.BOLD),
                ft.Text(state, size=12, color=ft.Colors.ON_SURFACE_VARIANT, visible=bool(state)),
                on_sw, ssid_f,
                ft.Divider(height=1),
                ft.Row([grid_f, freq_f], wrap=True, spacing=12), place_f,
                ft.OutlinedButton(r("rp_register"), icon=ft.Icons.APP_REGISTRATION, on_click=register),
            ], tight=True, spacing=8, width=500, scroll=ft.ScrollMode.AUTO),
            actions=[ft.TextButton(r("rp_cancel"), on_click=lambda _e: self.app.pop_dialog()),
                     ft.FilledButton(r("rp_save"), on_click=save)]))

