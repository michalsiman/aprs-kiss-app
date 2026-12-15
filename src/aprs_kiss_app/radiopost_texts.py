"""The RadioPost screen's texts (English and Czech for now; other languages read the English ones)."""

from __future__ import annotations

TEXTS: dict[str, dict[str, str]] = {
    "en": {
        "rp_in": "Inbox", "rp_out": "Outbox", "rp_sent": "Sent",
        "rp_new": "New message", "rp_call": "Call a gateway", "rp_hang_up": "Hang up",
        "rp_setup": "Account", "rp_gateway": "Gateway", "rp_log": "Log", "rp_no_log": "No call yet.",
        "rp_empty": "No messages here.",
        "rp_hint": "Mail goes out and comes in when you call a RadioPost gateway over packet radio (AX.25, "
                   "through your TNC).",
        "rp_no_account": "No RadioPost account on this device yet: set one up under Account.",
        "rp_calling": "Calling {remote}…", "rp_in_session": "In session with {remote}…",
        "rp_done": "{when}, {remote}: {received} received, {sent} sent",
        "rp_done_waiting": "{waiting} more wait at the post office",
        "rp_error": "RadioPost: {error}",
        "rp_from": "From", "rp_to": "To (RadioPost or e-mail addresses, separated by commas)",
        "rp_subject": "Subject", "rp_body": "Message", "rp_queued": "In the outbox: it goes out on the next call.",
        "rp_missing": "Fill in a recipient, the subject and the message.",
        "rp_reply": "Reply", "rp_delete": "Delete", "rp_close": "Close", "rp_cancel": "Cancel",
        "rp_failed": "Not sent: {code}",
        "rp_gw_call": "Gateway callsign", "rp_path": "Via (digipeaters, optional)", "rp_call_now": "Call",
        "rp_account_title": "RadioPost account",
        "rp_account_intro": "RadioPost is e-mail by amateur radio. Your address is at a post office, such as "
                            "name@radiopost.org; this device gets a key of its own, and the post office issues it a "
                            "credential.",
        "rp_address": "Address (name@post-office)", "rp_operator": "Your callsign", "rp_code": "Enrollment code",
        "rp_base_url": "Post office API (only when DNS does not give it)",
        "rp_enroll": "Enroll with a code", "rp_apply": "Apply for an account", "rp_name": "Name as licensed",
        "rp_contact": "E-mail for the post office's answer",
        "rp_apply_hint": "The post office's operators check your licence and decide; that may take days.",
        "rp_check": "Ask again", "rp_pending": "Application sent: waiting for the post office's operators.",
        "rp_declined": "The post office declined the application.",
        "rp_postcard": "The post office sends an enrollment code by post: enroll with it when it comes.",
        "rp_ready": "Account ready: {address} ({operator})",
        "rp_forget": "Remove the account from this device",
        "rp_forget_confirm": "This deletes this device's key and credential. Mail in the boxes stays. You can "
                             "enroll again with a new code. Remove?",
        "rp_gateway_title": "RadioPost gateway",
        "rp_gateway_intro": "Your station answers RadioPost calls on its own SSID and passes each caller's mail to "
                            "and from their post office over the Internet. Register it with your post office first.",
        "rp_gateway_on": "Run the gateway (everything else is off meanwhile, as with BBS SERVER)", "rp_gateway_ssid": "Gateway SSID",
        "rp_register": "Register the gateway", "rp_grid": "Locator", "rp_place": "Place",
        "rp_freq": "Frequency (MHz)", "rp_registered": "Registered: {call}",
        "rp_not_registered": "Not registered yet.", "rp_gateway_running": "Answering on {call}",
        "rp_gateway_callers": "In session: {callers}", "rp_save": "Save",
        "rp_working": "Working…",
        "rp_gateway_mode": "Gateway mode: only RadioPost calls are answered; APRS, the terminal and chat are off.",
    },
    "cs": {
        "rp_in": "Doručené", "rp_out": "K odeslání", "rp_sent": "Odeslané",
        "rp_new": "Nová zpráva", "rp_call": "Zavolat bránu", "rp_hang_up": "Zavěsit",
        "rp_setup": "Účet", "rp_gateway": "Brána", "rp_log": "Log", "rp_no_log": "Zatím žádné volání.",
        "rp_empty": "Tady nejsou žádné zprávy.",
        "rp_hint": "Pošta odejde a přijde, když zavoláš bránu RadioPost přes packet radio (AX.25 přes tvůj TNC).",
        "rp_no_account": "Na tomhle zařízení zatím není účet RadioPost: založ ho pod Účet.",
        "rp_calling": "Volám {remote}…", "rp_in_session": "Relace s {remote}…",
        "rp_done": "{when}, {remote}: přijato {received}, odesláno {sent}",
        "rp_done_waiting": "na poště čeká ještě {waiting}",
        "rp_error": "RadioPost: {error}",
        "rp_from": "Od", "rp_to": "Komu (adresy RadioPost nebo e-mailové, oddělené čárkou)",
        "rp_subject": "Předmět", "rp_body": "Zpráva", "rp_queued": "Ve složce K odeslání: odejde při příštím volání.",
        "rp_missing": "Vyplň adresáta, předmět a zprávu.",
        "rp_reply": "Odpovědět", "rp_delete": "Smazat", "rp_close": "Zavřít", "rp_cancel": "Zrušit",
        "rp_failed": "Neodesláno: {code}",
        "rp_gw_call": "Značka brány", "rp_path": "Přes (digipeatery, nepovinné)", "rp_call_now": "Zavolat",
        "rp_account_title": "Účet RadioPost",
        "rp_account_intro": "RadioPost je e-mail přes radioamatérské pásmo. Tvoje adresa je na poště, třeba "
                            "jmeno@radiopost.org; tohle zařízení dostane vlastní klíč a pošta mu vydá pověření.",
        "rp_address": "Adresa (jméno@pošta)", "rp_operator": "Tvoje značka", "rp_code": "Registrační kód",
        "rp_base_url": "API pošty (jen když ho nedá DNS)",
        "rp_enroll": "Zaregistrovat kódem", "rp_apply": "Požádat o účet", "rp_name": "Jméno jako v licenci",
        "rp_contact": "E-mail pro odpověď pošty",
        "rp_apply_hint": "Správci pošty ověří tvou licenci a rozhodnou; může to trvat i dny.",
        "rp_check": "Zeptat se znovu", "rp_pending": "Žádost odeslána: čeká na správce pošty.",
        "rp_declined": "Pošta žádost zamítla.",
        "rp_postcard": "Pošta posílá registrační kód poštou: až přijde, zaregistruj se s ním.",
        "rp_ready": "Účet připraven: {address} ({operator})",
        "rp_forget": "Odebrat účet z tohoto zařízení",
        "rp_forget_confirm": "Smaže klíč a pověření tohoto zařízení. Pošta ve složkách zůstane. Znovu se můžeš "
                             "zaregistrovat novým kódem. Odebrat?",
        "rp_gateway_title": "Brána RadioPost",
        "rp_gateway_intro": "Tvoje stanice odpovídá na volání RadioPost na vlastním SSID a předává poštu volajících "
                            "do jejich pošty a zpět přes internet. Nejdřív ji zaregistruj u své pošty.",
        "rp_gateway_on": "Spustit bránu (vše ostatní je mezitím vypnuté, jako u BBS SERVERU)", "rp_gateway_ssid": "SSID brány",
        "rp_register": "Zaregistrovat bránu", "rp_grid": "Lokátor", "rp_place": "Místo",
        "rp_freq": "Kmitočet (MHz)", "rp_registered": "Zaregistrována: {call}",
        "rp_not_registered": "Zatím nezaregistrována.", "rp_gateway_running": "Odpovídá na {call}",
        "rp_gateway_callers": "V relaci: {callers}", "rp_save": "Uložit",
        "rp_working": "Pracuji…",
        "rp_gateway_mode": "Režim brány: odpovídá se jen na volání RadioPost; APRS, terminál a chat jsou vypnuté.",
    },
}


def text(language: str, key: str, **kwargs: object) -> str:
    s = TEXTS.get(language, {}).get(key) or TEXTS["en"].get(key) or key
    return s.format(**kwargs) if kwargs else s
