"""
Freya Yachting — Flask Router
WhatsApp (Twilio) + Instagram DM (ManyChat) → n8n AI Webhook
Async Instagram: Returns immediately to ManyChat, sends reply via ManyChat API
"""

import os
import hmac
import json
import logging
import threading
import hashlib
import sqlite3
import time
from flask import Flask, request, jsonify
from twilio.twiml.messaging_response import MessagingResponse
from twilio.rest import Client
from twilio.request_validator import RequestValidator
import requests

N8N_WEBHOOK_URL = os.environ.get("N8N_WEBHOOK_URL", "https://freyayachting.app.n8n.cloud/webhook/whatsapp-ai")
# n8n webhook'u Header Auth ile korunur; doluysa her istekte X-Freya-Secret basligiyla gonderilir (bos ise baslik yok)
N8N_WEBHOOK_SECRET = os.environ.get("N8N_WEBHOOK_SECRET", "")
MANYCHAT_API_KEY = os.environ.get("MANYCHAT_API_KEY", "")
ADMIN_PHONE = os.environ.get("ADMIN_PHONE", "+908508402465")
PORT = int(os.environ.get("PORT", 5000))
# Twilio REST ile WhatsApp cevabi (API Key). Uc degisken de doluysa kullanilir, yoksa TwiML ile cevap verilir.
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_API_KEY_SID = os.environ.get("TWILIO_API_KEY_SID", "")
TWILIO_API_KEY_SECRET = os.environ.get("TWILIO_API_KEY_SECRET", "")
# Gelen uclarin dogrulamasi. TWILIO_AUTH_TOKEN doluysa /whatsapp/incoming icin X-Twilio-Signature, MANYCHAT_WEBHOOK_SECRET doluysa
# /manychat/instagram icin X-Freya-Secret basligi denetlenir (bossa o uc denetlenmez). TWILIO_WEBHOOK_URL: Twilio'da yazili adresin tam hali
# (bos ise X-Forwarded-Proto + Host'tan kurulur). GIRIS_DOGRULAMA=zorunlu tutmayan istegi 403 ile reddeder; baska her deger kayit modudur:
# tutmazsa yalniz gunluge yazilir, istek yine islenir.
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_WEBHOOK_URL = os.environ.get("TWILIO_WEBHOOK_URL", "")
MANYCHAT_WEBHOOK_SECRET = os.environ.get("MANYCHAT_WEBHOOK_SECRET", "")
GIRIS_DOGRULAMA = os.environ.get("GIRIS_DOGRULAMA", "kayit")

# Cift mesaj (22 Ara 2026, haftalik kalite taramasi): ayni gonderenden CIFT_PENCERE saniye icinde gelen ayni metin tek mesajdir; ikincisi n8n'e gitmez
# (iki cevap, ikincisi iletilemeyip hata cevabi doguruyordu). Gunicorn iki isci calistirir: durum sureclerce ortak sqlite dosyasinda (metin yalniz ozetiyle).
CIFT_PENCERE = float(os.environ.get("CIFT_PENCERE", "5"))
CIFT_DB = os.environ.get("CIFT_DB", "/tmp/freya-router-cift.sqlite")


def cift_mesaj_mi(kanal, gonderen, metin, simdi=None):
    """Ayni gonderenden pencere icinde ayni metin daha once geldiyse True. Hata olursa False (mesaj yutulmaz)."""
    if not gonderen or not metin:
        return False
    simdi = time.time() if simdi is None else simdi
    anahtar = hashlib.sha256(f"{kanal}|{gonderen}|{metin.strip()}".encode("utf-8")).hexdigest()
    try:
        con = sqlite3.connect(CIFT_DB, timeout=5, isolation_level=None)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS son (anahtar TEXT PRIMARY KEY, zaman REAL)")
            con.execute("BEGIN IMMEDIATE")
            satir = con.execute("SELECT zaman FROM son WHERE anahtar = ?", (anahtar,)).fetchone()
            cift = bool(satir) and simdi - satir[0] <= CIFT_PENCERE
            if not cift:
                con.execute("INSERT OR REPLACE INTO son (anahtar, zaman) VALUES (?, ?)", (anahtar, simdi))
            con.execute("DELETE FROM son WHERE zaman < ?", (simdi - 3600,))
            con.execute("COMMIT")
            return cift
        finally:
            con.close()
    except Exception as e:
        logger_cift = logging.getLogger(__name__)
        logger_cift.error(f"Cift mesaj denetimi calismadi, mesaj isleniyor: {e}")
        return False


app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def send_to_n8n(from_id, name, message, channel, media_url=None):
    try:
        response = requests.post(
            N8N_WEBHOOK_URL,
            json={
                "from": f"{channel}:{from_id}",
                "name": name,
                "message": message,
                "media_url": media_url
            },
            headers={"X-Freya-Secret": N8N_WEBHOOK_SECRET} if N8N_WEBHOOK_SECRET else None,
            timeout=120
        )
        response.raise_for_status()
        # Her zaman UTF-8: charset'siz text/* yanitinda requests latin-1 varsayar, Turkce harfler bozulur
        return json.loads(response.content.decode("utf-8"))
    except requests.exceptions.Timeout:
        logger.error("n8n webhook timeout")
        return {"reply": "Su anda yogunluk yasiyoruz, lutfen biraz sonra tekrar yazin."}
    except Exception as e:
        logger.error(f"n8n webhook error: {e}")
        return {"reply": "Bir sorun olustu, lutfen tekrar deneyin veya bizi arayin."}


def send_instagram_reply_async(subscriber_id, name, message):
    """Background thread: n8n'den cevap al, ManyChat API ile gonder"""
    try:
        ai_result = send_to_n8n(
            from_id=subscriber_id,
            name=name,
            message=message,
            channel="instagram"
        )

        logger.info(f"n8n response for Instagram: cevap {len(ai_result.get('reply') or '')} karakter")

        reply_text = ai_result.get("reply")
        if not reply_text:
            # n8n bilerek susar ({"reply": null, "ignored": true}: Arkadas isaretli kisi); aksi halde beklenmeyen bos cevap. Ikisinde de mesaj gonderilmez.
            if ai_result.get("ignored"):
                logger.info(f"Instagram: n8n sessiz kaldi (ignored), mesaj gonderilmedi ({mask_number(subscriber_id)})")
            else:
                logger.error(f"Instagram: n8n bos cevap dondu, mesaj gonderilmedi ({mask_number(subscriber_id)})")
            return

        if len(reply_text) > 1000:
            reply_text = reply_text[:997] + "..."

        logger.info(f"Sending Instagram reply via ManyChat API ({len(reply_text)} chars)")

        # ManyChat API ile mesaj gonder
        manychat_response = requests.post(
            "https://api.manychat.com/fb/sending/sendContent",
            headers={
                "Authorization": f"Bearer {MANYCHAT_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "subscriber_id": int(subscriber_id),
                "data": {
                    "version": "v2",
                    "content": {
                        "type": "instagram",
                        "messages": [
                            {
                                "type": "text",
                                "text": reply_text
                            }
                        ]
                    }
                }
            },
            timeout=30
        )

        logger.info(f"ManyChat API response: {manychat_response.status_code} ({len(manychat_response.text)} karakter)")

    except Exception as e:
        logger.error(f"Instagram async reply error: {e}")


def mask_number(number):
    digits = "".join(c for c in str(number) if c.isdigit())
    return "***" + digits[-4:] if digits else "***"


def twilio_rest_ready():
    return bool(TWILIO_ACCOUNT_SID and TWILIO_API_KEY_SID and TWILIO_API_KEY_SECRET)


def send_whatsapp_reply_async(customer, business, clean_number, name, body, media_url):
    """Background thread: n8n'den cevap al, Twilio REST API ile gonder (Twilio webhook'u 15 sn'de vazgecer)"""
    who = mask_number(customer)
    try:
        ai_result = send_to_n8n(
            from_id=clean_number,
            name=name,
            message=body,
            channel="whatsapp",
            media_url=media_url
        )

        reply = ai_result.get("reply")
        if not isinstance(reply, str) or not reply.strip():
            logger.error(f"WhatsApp: n8n bos cevap dondu, mesaj gonderilmedi ({who})")
            return

        params = {"from_": business, "to": customer, "body": reply}
        media = ai_result.get("media")
        if media:
            params["media_url"] = [media]

        Client(TWILIO_API_KEY_SID, TWILIO_API_KEY_SECRET, TWILIO_ACCOUNT_SID).messages.create(**params)
        logger.info(f"WhatsApp cevap gonderildi ({who})")

    except Exception as e:
        logger.error(f"WhatsApp cevap gonderilemedi ({who}): {type(e).__name__} kod={getattr(e, 'code', '-')} http={getattr(e, 'status', '-')}")


def twilio_imzasi():
    """-> (sonuc, ayrinti): sonuc 'kapali' | 'gecerli' | 'gecersiz' | 'yok'. Imza ya da jeton gunluge yazilmaz."""
    if not TWILIO_AUTH_TOKEN:
        return "kapali", "TWILIO_AUTH_TOKEN yok"
    imza = request.headers.get("X-Twilio-Signature", "")
    if TWILIO_WEBHOOK_URL:
        url, kaynak = TWILIO_WEBHOOK_URL, "TWILIO_WEBHOOK_URL"
    else:
        proto = request.headers.get("X-Forwarded-Proto", request.scheme).split(",")[0].strip()
        host = request.headers.get("X-Forwarded-Host", request.host).split(",")[0].strip()
        url = f"{proto}://{host}{request.path}" + (f"?{request.query_string.decode()}" if request.query_string else "")
        kaynak = "basliklar"
    if not imza:
        return "yok", f"url kaynagi {kaynak}"
    gecerli = RequestValidator(TWILIO_AUTH_TOKEN).validate(url, request.form.to_dict(), imza)
    return ("gecerli" if gecerli else "gecersiz"), f"url kaynagi {kaynak}, adres {url}"


def manychat_sirri():
    """-> (sonuc, ayrinti): 'kapali' | 'gecerli' | 'gecersiz' | 'yok'. Deger gunluge yazilmaz (yalniz uzunluk)."""
    if not MANYCHAT_WEBHOOK_SECRET:
        return "kapali", "MANYCHAT_WEBHOOK_SECRET yok"
    gelen = request.headers.get("X-Freya-Secret", "")
    if not gelen:
        return "yok", "X-Freya-Secret basligi yok"
    return ("gecerli" if hmac.compare_digest(gelen, MANYCHAT_WEBHOOK_SECRET) else "gecersiz"), f"gelen uzunluk {len(gelen)}"


def giris_reddedilsin_mi(uc, sonuc, ayrinti):
    """Sonucu gunluge yazar; zorunlu modda tutmayan istek icin True doner (cagiran 403 verir)."""
    if sonuc in ("kapali", "gecerli"):
        logger.info(f"{uc} dogrulama: {sonuc}")
        return False
    if GIRIS_DOGRULAMA == "zorunlu":
        logger.warning(f"{uc} dogrulama: {sonuc} ({ayrinti}) - REDDEDILDI")
        return True
    logger.warning(f"{uc} dogrulama: {sonuc} ({ayrinti}) - KAYIT MODU, istek yine islendi")
    return False


@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "Freya Yachting Router",
        "channels": ["whatsapp", "instagram"]
    })


@app.route("/whatsapp/incoming", methods=["POST"])
def whatsapp_incoming():
    if giris_reddedilsin_mi("WhatsApp", *twilio_imzasi()):
        return "", 403
    try:
        from_number = request.form.get("From", "")
        body = request.form.get("Body", "")
        profile_name = request.form.get("ProfileName", "")
        media_url = request.form.get("MediaUrl0")
        num_media = int(request.form.get("NumMedia", 0))

        if not body and num_media == 0:
            resp = MessagingResponse()
            return str(resp)

        if not body and num_media > 0:
            body = "[Gorsel/Dosya gonderildi]"

        clean_number = from_number.replace("whatsapp:", "").replace("+", "")
        logger.info(f"WhatsApp mesaj: {mask_number(clean_number)} ({len(body)} karakter)")
        if cift_mesaj_mi("whatsapp", clean_number, body):
            logger.info(f"WhatsApp: ayni mesaj {CIFT_PENCERE:g} sn icinde ikinci kez geldi, tek mesaj sayildi ({mask_number(clean_number)})")
            return str(MessagingResponse())

        to_number = request.form.get("To", "")
        if twilio_rest_ready() and to_number:
            # Twilio'ya hemen bos TwiML don, cevabi arka planda REST ile gonder
            threading.Thread(
                target=send_whatsapp_reply_async,
                args=(from_number, to_number, clean_number, profile_name or "WhatsApp Kullanici", body, media_url)
            ).start()
            return str(MessagingResponse())

        ai_result = send_to_n8n(
            from_id=clean_number,
            name=profile_name or "WhatsApp Kullanici",
            message=body,
            channel="whatsapp",
            media_url=media_url
        )

        logger.info(f"n8n response for WhatsApp: cevap {len(ai_result.get('reply') or '')} karakter")

        resp = MessagingResponse()
        msg = resp.message(ai_result.get("reply", ""))
        media = ai_result.get("media")
        if media:
            msg.media(media)
        return str(resp)

    except Exception as e:
        logger.error(f"WhatsApp error: {e}")
        resp = MessagingResponse()
        resp.message("Bir sorun olustu, lutfen tekrar deneyin.")
        return str(resp)


@app.route("/manychat/instagram", methods=["POST"])
def manychat_incoming():
    if giris_reddedilsin_mi("ManyChat", *manychat_sirri()):
        return jsonify({"status": "forbidden"}), 403
    try:
        data = request.json
        # Musteri verisi (ad, kimlik, mesaj) gunluge yazilmaz: yalniz gelen alan adlari
        logger.info(f"ManyChat veri alanlari: {sorted(data.keys()) if isinstance(data, dict) else type(data).__name__}")

        subscriber_id = ""
        name = "Instagram Kullanici"
        message = ""

        if "id" in data:
            subscriber_id = str(data["id"])
        elif "subscriber_id" in data:
            subscriber_id = str(data["subscriber_id"])
        elif "user_id" in data:
            subscriber_id = str(data["user_id"])

        if "name" in data:
            name = data["name"]
        elif "first_name" in data:
            first = data.get("first_name", "")
            last = data.get("last_name", "")
            name = f"{first} {last}".strip() or "Instagram Kullanici"
        elif "full_name" in data:
            name = data["full_name"]

        if "message" in data:
            message = data["message"]
        elif "last_input_text" in data:
            message = data["last_input_text"]
        elif "text" in data:
            message = data["text"]

        if not message:
            return jsonify({"status": "no_message"}), 200

        logger.info(f"Instagram DM: {mask_number(subscriber_id)} ({len(message)} karakter)")
        if cift_mesaj_mi("instagram", subscriber_id, message):
            logger.info(f"Instagram: ayni mesaj {CIFT_PENCERE:g} sn icinde ikinci kez geldi, tek mesaj sayildi ({mask_number(subscriber_id)})")
            return jsonify({"status": "duplicate"}), 200

        # Background thread'de n8n'e gonder ve ManyChat API ile yanit gonder
        thread = threading.Thread(
            target=send_instagram_reply_async,
            args=(subscriber_id, name, message)
        )
        thread.start()

        # ManyChat'e hemen bos response don (timeout olmaz)
        return jsonify({"status": "processing"}), 200

    except Exception as e:
        logger.error(f"ManyChat error: {e}")
        return jsonify({"status": "error"}), 200


if __name__ == "__main__":
    logger.info(f"Freya Router baslatiliyor - Port: {PORT}")
    app.run(host="0.0.0.0", port=PORT, debug=False)
