"""Konversi chat id gaya WAHA <-> JID WhatsApp.

WAHA memakai '628xx@c.us' untuk nomor HP; whatsmeow memakai '628xx@s.whatsapp.net'.
'@lid' = ID tersembunyi (WhatsApp menyembunyikan nomor HP), '@g.us' = grup.
"""


def jid_to_chat_id(user: str, server: str) -> str:
    if not user:
        return ""
    if server == "s.whatsapp.net":
        server = "c.us"
    return f"{user}@{server}"


def chat_id_to_parts(chat_id: str) -> tuple[str, str]:
    """'628xx@c.us' -> ('628xx', 's.whatsapp.net'); '628xx' -> nomor HP; '123@lid' -> ('123', 'lid')."""
    chat_id = chat_id.strip()
    user, _, server = chat_id.partition("@")
    user = user.split(":")[0]  # buang nomor device (628xx:12@s.whatsapp.net)
    if not server or server == "c.us":
        server = "s.whatsapp.net"
    if not user or not (user.isdigit() or server in ("lid", "g.us")):
        raise ValueError(f"chatId tidak valid: {chat_id!r}")
    return user, server
