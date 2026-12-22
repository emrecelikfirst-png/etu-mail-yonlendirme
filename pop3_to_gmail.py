"""ETÜ POP3 kutusundaki yeni iletileri Gmail gelen kutusuna kopyalar.

- Üniversite kutusundan hiçbir şey silinmez (sadece okunur).
- İletiler Gmail'e IMAP APPEND ile, orijinal gönderen ve tarihle eklenir.
- Kayıtlara konu, gönderen, adres ya da sunucu yanıtı yazılmaz (açık depo için).
- Daha önce kopyalananlar seen_uids.json içinde UIDL ile tutulur ve her
  kopyadan hemen sonra kaydedilir (yarıda kesilen çalıştırma çift kopya
  bırakmaz).
- İlk çalıştırmada mevcut iletiler kopyalanmaz, sadece "görüldü" sayılır
  (INITIAL_IMPORT=true verilirse hepsi kopyalanır).

Sunucuya geçici olarak ulaşılamazsa (zaman aşımı, bağlantı reddi/kopması,
DNS) birkaç kez kısa bekleyip yeniden dener. Yine olmazsa çalıştırmayı
başarısız saymadan bitirir; bir sonraki çalıştırma kaldığı yerden devam eder.
Sunucuya UNREACHABLE_ALERT_MINUTES (varsayılan 120) dakikadan uzun süredir hiç
ulaşılamıyorsa çalıştırma bilerek başarısız olur, böylece bildirim gelir.
Şifre hatası gibi gerçek hatalarda çalıştırma her zaman başarısız olur.

Gerekli ortam değişkenleri (GitHub Secrets):
  POP_USER, POP_PASS, GMAIL_USER, GMAIL_APP_PASS
İsteğe bağlı: POP_HOST (varsayılan mail.etu.edu.tr), POP_PORT (995),
  GMAIL_LABEL (varsayılan INBOX), INITIAL_IMPORT (false),
  CONNECT_ATTEMPTS (3), SOCKET_TIMEOUT (30), UNREACHABLE_ALERT_MINUTES (120)
"""
import email
import email.utils
import imaplib
import json
import os
import poplib
import socket
import ssl
import sys
import time

STATE_FILE = "state/seen_uids.json"
OUTAGE_FILE = "state/outage.json"

# Geçici sayılan ağ hataları: zaman aşımı, bağlantı reddi/kopması, DNS,
# TLS el sıkışması sırasında kopma. Şifre hatası (poplib.error_proto,
# imaplib.IMAP4.error) bunlara dahil değildir.
TRANSIENT = (
    TimeoutError,
    socket.timeout,
    socket.gaierror,
    ConnectionError,  # ConnectionRefused/Reset/Aborted, BrokenPipe
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
    EOFError,
    imaplib.IMAP4.abort,
)


class Unreachable(Exception):
    """Denemeler bitti, sunucuya hâlâ ulaşılamıyor."""


def env(name, default=None, required=False):
    val = os.environ.get(name, default)
    if required and not val:
        sys.exit(f"Eksik ayar: {name}")
    return val


def is_transient(exc):
    if isinstance(exc, TRANSIENT):
        return True
    # "Network is unreachable", "No route to host" gibi düz OSError'lar
    return type(exc) is OSError


def with_retry(what, func):
    """func'ı birkaç kez dener; geçici hatada kısa bekler, sonra Unreachable."""
    attempts = max(1, int(env("CONNECT_ATTEMPTS", "3")))
    for i in range(1, attempts + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001
            if not is_transient(exc):
                raise
            print(f"{what}: deneme {i}/{attempts} olmadı ({type(exc).__name__}).")
            if i == attempts:
                raise Unreachable(what) from exc
            time.sleep(15 * i)  # 15 sn, 30 sn ...


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def load_state():
    data = load_json(STATE_FILE)
    return None if data is None else set(data)


def save_state(uids):
    save_json(STATE_FILE, sorted(uids))


def close_quietly(conn):
    try:
        if isinstance(conn, poplib.POP3):
            conn.quit()  # DELE çağrılmadığı için hiçbir ileti silinmez
        else:
            conn.logout()
    except Exception:  # noqa: BLE001
        pass


def connect_pop():
    timeout = int(env("SOCKET_TIMEOUT", "30"))
    pop = poplib.POP3_SSL(env("POP_HOST", "mail.etu.edu.tr"),
                          int(env("POP_PORT", "995")), timeout=timeout)
    try:
        pop.user(env("POP_USER", required=True))
        pop.pass_(env("POP_PASS", required=True))
    except BaseException:
        close_quietly(pop)
        raise
    return pop


def connect_imap():
    timeout = int(env("SOCKET_TIMEOUT", "30"))
    imap = imaplib.IMAP4_SSL("imap.gmail.com", timeout=timeout)
    try:
        imap.login(env("GMAIL_USER", required=True),
                   env("GMAIL_APP_PASS", required=True))
    except BaseException:
        close_quietly(imap)
        raise
    return imap


def main():
    pop = with_retry("ETÜ sunucusu", connect_pop)
    imap = None
    try:
        _, listing, _ = pop.uidl()
        server = {}
        for line in listing:
            num, uid = line.decode().split(" ", 1)
            server[uid] = int(num)

        seen = load_state()
        if seen is None and env("INITIAL_IMPORT", "false").lower() != "true":
            save_state(set(server))
            print(f"İlk çalıştırma: {len(server)} mevcut ileti görüldü sayıldı, kopyalanmadı.")
            return
        seen = seen or set()

        new = [uid for uid in server if uid not in seen]
        if not new:
            save_state(seen & set(server))  # sunucudan silinenleri temizle
            print("Yeni ileti yok.")
            return

        imap = with_retry("Gmail", connect_imap)
        label = env("GMAIL_LABEL", "INBOX")

        copied = failed = 0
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
                failed += 1
                continue
            seen.add(uid)
            copied += 1
            save_state(seen & set(server))  # her kopyadan hemen sonra kaydet

        save_state(seen & set(server))
        print(f"{copied} yeni ileti Gmail'e kopyalandı.")
        if failed:
            print(f"{failed} ileti kopyalanamadı, sonraki çalıştırmada tekrar denenecek.")
    finally:
        if imap is not None:
            close_quietly(imap)
        close_quietly(pop)


def record_outage():
    """Kesintinin kaç dakikadır sürdüğünü döndürür."""
    data = load_json(OUTAGE_FILE) or {}
    since = data.get("since") or time.time()
    save_json(OUTAGE_FILE, {"since": since})
    return (time.time() - since) / 60


def clear_outage():
    try:
        os.remove(OUTAGE_FILE)
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    # Açık depoda kayıtlar herkese görünür: hata ayrıntısı (adres, konu,
    # sunucu yanıtı) yazdırmadan sadece genel bir satır bırak.
    try:
        main()
        clear_outage()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, Unreachable) or is_transient(exc):
            minutes = record_outage()
            limit = int(env("UNREACHABLE_ALERT_MINUTES", "120"))
            if minutes >= limit:
                print(f"Sunucuya {int(minutes)} dakikadır ulaşılamıyor.")
                sys.exit(1)
            print("Sunucuya şu an ulaşılamadı; sonraki çalıştırma kaldığı yerden devam edecek.")
            sys.exit(0)
        print(f"Hata: {type(exc).__name__}")
        sys.exit(1)
