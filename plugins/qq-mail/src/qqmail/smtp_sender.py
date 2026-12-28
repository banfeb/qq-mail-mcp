"""One authenticated SMTP submission per approved action."""

from __future__ import annotations

import smtplib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from .contracts import Delivery, MailError


def _failure(code: int) -> MailError:
    return MailError(
        "smtp_rejected",
        f"SMTP 拒绝本次提交（{code}）。请检查地址、大小和发信限制。",
        retryable=400 <= code < 500,
    )


def _auth_error(method: str, code: int) -> MailError:
    if code in {500, 501, 502, 503, 504}:
        hint = "服务器未接受认证命令，请检查客户端兼容性。"
    elif 400 <= code < 500:
        hint = "服务器暂时无法完成认证，请稍后再试。"
    else:
        hint = "请检查 SMTP 服务开关、授权码和账号登录限制。"
    return MailError(
        "authentication_failed",
        f"SMTP 登录失败（{method}，{code}），尚未提交邮件。{hint}",
        retryable=400 <= code < 500,
    )


def _send_data(client: smtplib.SMTP_SSL, raw: bytes) -> None:
    # After DATA a lost response may mean the message was already accepted.
    unknown = MailError("outcome_unknown", "SMTP 最终响应异常。请核实结果，切勿自动重发。")
    try:
        code, _ = client.data(raw)
    except smtplib.SMTPDataError as exc:
        if 400 <= exc.smtp_code < 600:
            raise _failure(exc.smtp_code) from None
        raise unknown from None
    except (OSError, smtplib.SMTPException):
        raise unknown from None
    if 400 <= code < 600:
        raise _failure(code)
    if code != 250:
        raise unknown


class SmtpSender:
    def __init__(self, address: str, auth_code: str):
        self.address = address
        self._secret = auth_code

    def _authenticate(self, client: smtplib.SMTP_SSL) -> str:
        # SMTP.login() tries PLAIN first. QQ may advertise PLAIN but reject
        # that exchange and subsequent LOGIN on the same connection with 502.
        offered = set(client.esmtp_features.get("auth", "").upper().split())
        methods = (
            ("LOGIN", client.auth_login, False),
            ("PLAIN", client.auth_plain, True),
            ("CRAM-MD5", client.auth_cram_md5, False),
        )
        for name, responder, initial in methods:
            if name not in offered:
                continue
            client.user, client.password = self.address, self._secret
            try:
                code, _ = client.auth(name, responder, initial_response_ok=initial)
            except smtplib.SMTPAuthenticationError as exc:
                raise _auth_error(name, exc.smtp_code) from None
            finally:
                client.user = client.password = None
            # smtplib also accepts 503 (already authenticated), which cannot
            # establish our identity on a new connection. Never retry AUTH.
            if code != 235:
                raise _auth_error(name, code)
            return name
        raise MailError("smtp_unavailable", "服务器未提供兼容的 SMTP 认证方式，尚未提交邮件。")

    @contextmanager
    def _session(self) -> Iterator[tuple[smtplib.SMTP_SSL, str]]:
        client = None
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
            method = self._authenticate(client)
            yield client, method
        except smtplib.SMTPResponseException as exc:
            raise _failure(exc.smtp_code) from None
        except ssl.SSLCertVerificationError:
            raise MailError("tls_failed", "无法验证 SMTP 证书，连接已停止。") from None
        except (OSError, smtplib.SMTPException):
            raise MailError(
                "smtp_unavailable", "SMTP 连接失败，尚未提交邮件。", retryable=True
            ) from None
        finally:
            if client is not None:
                with suppress(Exception):
                    client.close()

    def probe(self) -> dict:
        """Only authenticate. Never issue MAIL FROM, RCPT TO or DATA."""
        with self._session() as (_, method):
            return {"authenticated": True, "method": method, "code": 235}

    def submit(self, sender: str, recipients: list[str], raw: bytes) -> Delivery:
        with self._session() as (client, _):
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
            _send_data(client, raw)
            return Delivery(accepted, rejected)
