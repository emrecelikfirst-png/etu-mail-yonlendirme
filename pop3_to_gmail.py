"""ETÜ POP3 kutusundaki yeni iletileri Gmail gelen kutusuna kopyalar.

- Üniversite kutusundan hiçbir şey silinmez (sadece okunur).
- İletiler Gmail'e IMAP APPEND ile, orijinal gönderen ve tarihle eklenir.
- Kayıtlara konu, gönderen ya da adres yazılmaz (açık depo için).
- Daha önce kopyalananlar seen_uids.json içinde UIDL ile tutulur.
- İlk çalıştırmada mevcut iletiler kopyalanmaz, sadece "görüldü" sayılır
  (INITIAL_IMPORT=true verilirse hepsi kopyalanır).

Gerekli ortam değişkenleri (GitHub Secrets):
  POP_USER, POP_PASS, GMAIL_USER, GMAIL_APP_PASS
İsteğe bağlı: POP_HOST (varsayılan mail.etu.edu.tr), POP_PORT (995),
  GMAIL_LABEL (varsayılan INBOX), INITIAL_IMPORT (false)
"""
import email
import email.utils
import imaplib
import json
import os
import poplib
import sys
import time

STATE_FILE = "state/seen_uids.json"


def env(name, default=None, required=False):
    val = os.environ.get(name, default)
    if required and not val:
        sys.exit(f"Eksik ayar: {name}")
    return val


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return None


def save_state(uids):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(uids), f)


def main():
    pop_host = env("POP_HOST", "mail.etu.edu.tr")
    pop_port = int(env("POP_PORT", "995"))
    pop = poplib.POP3_SSL(pop_host, pop_port, timeout=60)
    pop.user(env("POP_USER", required=True))
    pop.pass_(env("POP_PASS", required=True))

    _, listing, _ = pop.uidl()
    server = {}
    for line in listing:
        num, uid = line.decode().split(" ", 1)
        server[uid] = int(num)

    seen = load_state()
    if seen is None and env("INITIAL_IMPORT", "false").lower() != "true":
        save_state(set(server))
        pop.quit()
        print(f"İlk çalıştırma: {len(server)} mevcut ileti görüldü sayıldı, kopyalanmadı.")
        return
    seen = seen or set()

    new = [uid for uid in server if uid not in seen]
    if not new:
        # Sunucudan silinmiş UID'leri de durumdan temizle
        save_state(seen & set(server))
        pop.quit()
        print("Yeni ileti yok.")
        return

    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    imap.login(env("GMAIL_USER", required=True), env("GMAIL_APP_PASS", required=True))
    label = env("GMAIL_LABEL", "INBOX")

    copied = 0
    for uid in sorted(new, key=lambda u: server[u]):
        _, lines, _ = pop.retr(server[uid])
        raw = b"\r\n".join(lines) + b"\r\n"
        msg = email.message_from_bytes(raw)
        ts = time.time()
        if msg.get("Date"):
            parsed = email.utils.parsedate_tz(msg["Date"])
            if parsed:
                ts = email.utils.mktime_tz(parsed)
        typ, _ = imap.append(label, None, imaplib.Time2Internaldate(ts), raw)
        if typ != "OK":
            print("Bir ileti kopyalanamadı.")
            continue
        seen.add(uid)
        copied += 1

    imap.logout()
    pop.quit()  # POP3'te DELE çağrılmadığı için hiçbir ileti silinmez
    save_state(seen & set(server))
    print(f"{copied} yeni ileti Gmail'e kopyalandı.")


if __name__ == "__main__":
    # Açık depoda kayıtlar herkese görünür: hata ayrıntısı (adres, konu,
    # sunucu yanıtı) yazdırmadan sadece genel bir satır bırak.
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"Hata: {type(exc).__name__}")
        sys.exit(1)
