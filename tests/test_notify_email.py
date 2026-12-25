import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"tag"/"scripts"))
import notify_email

class NotifyEmail(unittest.TestCase):
    def test_ssl_and_fixed_recipient(self):
        with tempfile.TemporaryDirectory() as tmp:
            pw=Path(tmp)/"secret";pw.write_text("example");pw.chmod(0o600)
            cfg=dict(host="smtp.example.test",username="bot@example.test",password_file=str(pw),
                     tls="ssl",from_="bot@example.test",to=["owner@example.test"])
            cfg["from"]=cfg.pop("from_")
            smtp=MagicMock()
            smtp.__enter__.return_value=smtp
            smtp.send_message.return_value={}
            with patch.object(notify_email.smtplib,"SMTP_SSL",return_value=smtp) as server:
                notify_email.send(cfg,"Tag: service unavailable\nTry again soon.")
                server.assert_called_once()
                smtp.login.assert_called_once_with("bot@example.test","example")
                msg=smtp.send_message.call_args.args[0]
                self.assertEqual(msg["Subject"],"Tag: service unavailable")
                self.assertEqual(smtp.send_message.call_args.kwargs["to_addrs"],["owner@example.test"])
    def test_starttls_and_refusal(self):
        cfg={"host":"smtp.example.test","tls":"starttls","from":"bot@example.test","to":"owner@example.test"}
        smtp=MagicMock();smtp.__enter__.return_value=smtp
        smtp.send_message.return_value={"owner@example.test":(550,b"refused")}
        with patch.object(notify_email.smtplib,"SMTP",return_value=smtp):
            with self.assertRaises(RuntimeError):notify_email.send(cfg,"Test")
            smtp.starttls.assert_called_once()
        with self.assertRaises(ValueError):notify_email.send(dict(cfg,tls="none"),"Test")
