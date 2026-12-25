"""Optional email delivery for Tag's --notify hook. Uses a private SMTP config."""
import argparse
from email.message import EmailMessage
import json
from pathlib import Path
import smtplib
import ssl


def send(settings, text):
    mode = settings.get("tls", "ssl")
    if mode not in ("ssl", "starttls"):
        raise ValueError("SMTP tls must be ssl or starttls")
    to = settings["to"]
    if isinstance(to, str):
        to = [to]
    if not isinstance(to, list) or not to or not all(isinstance(v, str) and v.strip() for v in to):
        raise ValueError("Set one or more fixed email recipients")
    host = settings["host"]
    port = int(settings.get("port", 465 if mode == "ssl" else 587))
    password = None
    username = settings.get("username")
    if username:
        secret = Path(settings["password_file"]).expanduser()
        if secret.stat().st_mode & 0o077:
            raise ValueError("SMTP password file must be private (chmod 600)")
        password = secret.read_text().strip()
        if not password:
            raise ValueError("SMTP password file is empty")
    subject = next(iter(text.splitlines()), "Tag notification").strip()[:160] or "Tag notification"
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings["from"]
    message["To"] = ", ".join(to)
    message.set_content(text)
    context = ssl.create_default_context()
    client = smtplib.SMTP_SSL(host, port, context=context, timeout=30) if mode == "ssl" else smtplib.SMTP(host, port, timeout=30)
    with client:
        if mode == "starttls":
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        if username:
            client.login(username, password)
        refused = client.send_message(message, to_addrs=to)
        if refused:
            raise RuntimeError("SMTP refused one or more configured recipients")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path, required=True, help="Private SMTP JSON file, not shared or committed")
    p.add_argument("message", help="Message appended by Tag")
    a = p.parse_args()
    try:
        if a.config.stat().st_mode & 0o077:
            raise ValueError("SMTP config must be private (chmod 600)")
        send(json.loads(a.config.read_text()), a.message)
    except (OSError, ValueError, KeyError, TypeError, smtplib.SMTPException, RuntimeError) as exc:
        # Do not log SMTP responses, passwords, email addresses or server details.
        p.exit(1, "Tag email delivery failed: " + type(exc).__name__ + "\n")
    print("Tag email accepted by SMTP")


if __name__ == "__main__":
    main()
