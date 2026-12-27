"""One authenticated SMTP submission per approved action."""

from __future__ import annotations

import smtplib
import ssl
from contextlib import suppress

from .contracts import Delivery, MailError


def _failure(code: int) -> MailError:
    return MailError(
        "smtp_rejected",
        f"SMTP 拒绝本次提交（{code}）。请检查地址、大小和发信限制。",
        retryable=400 <= code < 500,
    )


class SmtpSender:
    def __init__(self, address: str, auth_code: str):
        self.address = address
        self._secret = auth_code

    def submit(self, sender: str, recipients: list[str], raw: bytes) -> Delivery:
        client = None
        sending = False
        try:
            client = smtplib.SMTP_SSL(
                host="smtp.qq.com",
                port=465,
                timeout=25,
                context=ssl.create_default_context(),
                local_hostname="[127.0.0.1]",
            )
            client.set_debuglevel(0)
            code, _ = client.ehlo()
            if code != 250:
                raise _failure(code)
            client.login(self.address, self._secret, initial_response_ok=False)
            options = []
            if client.has_extn("size"):
                limit = client.esmtp_features["size"].strip()
                if limit.isdecimal() and 0 < int(limit) < len(raw):
                    raise MailError("message_too_large", "邮件超过 SMTP 服务器公布的大小上限。")
                options = [f"size={len(raw)}"]
            code, _ = client.mail(sender, options)
            if code != 250:
                raise _failure(code)
            accepted, rejected = [], {}
            for address in recipients:
                code, _ = client.rcpt(address)
                if code in {250, 251, 252}:
                    accepted.append(address)
                elif code == 421:
                    raise _failure(code)
                else:
                    rejected[address] = code
            if not accepted:
                return Delivery([], rejected)
            # If the DATA response is lost the server may already have accepted
            # the entire message. Retrying could deliver duplicates.
            sending = True
            code, _ = client.data(raw)
            if 400 <= code < 600:
                raise _failure(code)
            if code != 250:
                raise MailError("outcome_unknown", "SMTP 最终响应无效。请核实结果，切勿自动重发。")
            return Delivery(accepted, rejected)
        except smtplib.SMTPAuthenticationError:
            raise MailError(
                "authentication_failed", "SMTP 登录失败，请检查授权码、服务开关和登录限制。"
            ) from None
        except smtplib.SMTPResponseException as exc:
            if sending and not (isinstance(exc, smtplib.SMTPDataError) and 400 <= exc.smtp_code < 600):
                raise MailError(
                    "outcome_unknown", "SMTP 最终响应异常。请核实结果，切勿自动重发。"
                ) from None
            raise _failure(exc.smtp_code) from None
        except ssl.SSLCertVerificationError:
            raise MailError("tls_failed", "无法验证 SMTP 证书，连接已停止。") from None
        except (OSError, smtplib.SMTPException):
            if sending:
                raise MailError(
                    "outcome_unknown", "SMTP 提交结果未知。请核实已发送邮件，切勿自动重发。"
                ) from None
            raise MailError(
                "smtp_unavailable", "SMTP 连接失败，尚未提交邮件。", retryable=True
            ) from None
        finally:
            if client is not None:
                # A failure to close must never change an acknowledged delivery.
                with suppress(Exception):
                    client.close()
