from __future__ import annotations

import ipaddress
import re
from difflib import SequenceMatcher
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from urllib.parse import urlsplit

from app.core.events import EventType, TenantBoundEvent
from app.core.tenancy import Permission, TenantContext, TenantContextError, require_permission
from app.modules.base import DetectionFinding, DetectionResult, ModuleKey, Severity


DETECTOR_VERSION = "phishing-rules-0.1.0"
MAX_URL_LENGTH = 4096
MAX_EMAIL_BYTES = 256 * 1024
MAX_EMAIL_TEXT_BYTES = 64 * 1024
_URL_PATTERN = re.compile(r"(?i)\bhttps?://[^\s<>'\"]{1,2048}")
_URGENCY_PATTERN = re.compile(
    r"\b(urgent|immediately|within\s+24\s+hours|suspended|verify\s+now|"
    r"password\s+expires|act\s+now|payment\s+overdue|account\s+locked)\b",
    re.IGNORECASE,
)
_SUSPICIOUS_PATH_TERMS = frozenset({
    "login", "signin", "verify", "secure", "wallet", "password",
    "account", "otp", "update", "unlock", "confirm",
})


def canonical_domain(value: str) -> str:
    """Validate and IDNA-normalise a domain, without accepting URLs or IP literals."""
    candidate = value.strip().rstrip(".").lower()
    if not candidate or len(candidate) > 253 or "://" in candidate or "/" in candidate or "@" in candidate:
        raise ValueError("Enter a hostname only, without a scheme, path, credentials or port.")
    try:
        ipaddress.ip_address(candidate.strip("[]"))
    except ValueError:
        pass
    else:
        raise ValueError("Protected domains must be DNS hostnames, not IP addresses.")
    try:
        ascii_domain = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("Domain could not be IDNA-normalised.") from exc
    labels = ascii_domain.split(".")
    if len(labels) < 2 or any(
        not label or len(label) > 63
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in labels
    ):
        raise ValueError("Enter a fully-qualified DNS hostname.")
    return ascii_domain


def _domain_matches(host: str, protected: str) -> bool:
    return host == protected or host.endswith("." + protected)


def _brand_similarity(host: str, protected_domains: tuple[str, ...] | list[str]) -> tuple[int, bool]:
    if not host or not protected_domains:
        return 0, False
    best = 0.0
    mismatch = False
    labels = [label for label in host.split(".") if label not in {"www", "com", "net", "org", "co", "ug", "ke", "tz"}]
    for protected in protected_domains:
        canonical = canonical_domain(protected)
        if _domain_matches(host, canonical):
            continue
        brand_label = canonical.split(".")[0]
        for label in labels:
            similarity = SequenceMatcher(None, label, brand_label).ratio()
            if similarity > best:
                best = similarity
                mismatch = True
    return round(best * 100), mismatch and best >= 0.76


def analyse_url_features(
    url: str,
    protected_domains: tuple[str, ...] | list[str] = (),
) -> tuple[dict[str, int | bool], str]:
    """Inspect URL syntax only. Never resolve DNS, open sockets or fetch the URL."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url is required")
    raw = url.strip()
    if len(raw) > MAX_URL_LENGTH:
        raise ValueError(f"url must be at most {MAX_URL_LENGTH} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise ValueError("url contains control characters")
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        host_input = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("url is malformed") from exc
    if scheme not in {"http", "https"} or not parsed.netloc or not host_input:
        raise ValueError("Only absolute HTTP or HTTPS URLs with a hostname are accepted.")

    try:
        host = host_input.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("URL hostname could not be IDNA-normalised.") from exc
    if len(host) > 253 or any(
        not label or len(label) > 63
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in host.split(".")
    ):
        raise ValueError("URL hostname is invalid")

    ip_literal = False
    non_public_ip_literal = False
    try:
        address = ipaddress.ip_address(host.strip("[]"))
        ip_literal = True
        non_public_ip_literal = not address.is_global
    except ValueError:
        pass

    port_is_unusual = port is not None and port not in ({443} if scheme == "https" else {80})
    userinfo_present = parsed.username is not None or parsed.password is not None
    punycode = "xn--" in host
    labels = host.split(".")
    subdomain_depth = max(0, len(labels) - 2)
    similarity, brand_mismatch = _brand_similarity(host, protected_domains)
    path_terms = set(re.findall(r"[a-z0-9]+", parsed.path.lower()))
    suspicious_term_count = len(path_terms & _SUSPICIOUS_PATH_TERMS)

    features: dict[str, int | bool] = {
        "url_length": len(raw),
        "https": scheme == "https",
        "punycode": punycode,
        "ip_literal": ip_literal,
        "non_public_ip_literal": non_public_ip_literal,
        "unusual_port": port_is_unusual,
        "userinfo_present": userinfo_present,
        "subdomain_depth": min(subdomain_depth, 20),
        "brand_similarity_score": similarity,
        "brand_domain_mismatch": brand_mismatch,
        "suspicious_path_term_count": suspicious_term_count,
    }
    return features, host


def analyse_email_features(
    raw_email: str,
    protected_domains: tuple[str, ...] | list[str] = (),
) -> dict[str, int | bool]:
    """Parse RFC-style email headers and safe text metadata; never execute attachments."""
    if not isinstance(raw_email, str) or not raw_email.strip():
        raise ValueError("email content is required")
    encoded = raw_email.encode("utf-8", errors="replace")
    if len(encoded) > MAX_EMAIL_BYTES:
        raise ValueError(f"email content must be no larger than {MAX_EMAIL_BYTES} bytes")

    message = BytesParser(policy=policy.default).parsebytes(encoded)
    defects_present = bool(getattr(message, "defects", ()))
    from_pairs = getaddresses(message.get_all("From", []))
    reply_pairs = getaddresses(message.get_all("Reply-To", []))
    sender_addresses = [address for _, address in from_pairs if "@" in address]
    reply_addresses = [address for _, address in reply_pairs if "@" in address]
    sender_domain = sender_addresses[0].rsplit("@", 1)[-1].strip().lower() if sender_addresses else ""
    reply_domain = reply_addresses[0].rsplit("@", 1)[-1].strip().lower() if reply_addresses else ""
    try:
        sender_domain = canonical_domain(sender_domain) if sender_domain else ""
        reply_domain = canonical_domain(reply_domain) if reply_domain else ""
    except ValueError:
        sender_domain = ""
        reply_domain = ""

    reply_to_mismatch = bool(sender_domain and reply_domain and sender_domain != reply_domain)
    brand_similarity, brand_mismatch = _brand_similarity(sender_domain, protected_domains)

    auth_headers = " ".join(str(value) for value in message.get_all("Authentication-Results", []))
    auth_lower = auth_headers.lower()

    def auth_result(mechanism: str, result: str) -> bool:
        return bool(re.search(rf"(?:^|[;\s]){mechanism}\s*=\s*{result}(?:[;\s]|$)", auth_lower))

    spf_fail = auth_result("spf", "fail")
    dkim_fail = auth_result("dkim", "fail")
    dmarc_fail = auth_result("dmarc", "fail")
    spf_softfail = auth_result("spf", "softfail")

    attachment_count = 0
    text_parts: list[str] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        if disposition == "attachment" or filename:
            attachment_count += 1
            continue
        if part.get_content_type() == "text/plain":
            try:
                body = part.get_content()
                if isinstance(body, str):
                    remaining = max(0, MAX_EMAIL_TEXT_BYTES - sum(len(item.encode("utf-8", errors="ignore")) for item in text_parts))
                    if remaining:
                        text_parts.append(body[:remaining])
            except (LookupError, UnicodeError, ValueError):
                continue

    text_body = "\n".join(text_parts)
    urls = [match.group(0).rstrip(".,;:!?)]}") for match in _URL_PATTERN.finditer(text_body)]
    url_features: list[dict[str, int | bool]] = []
    for candidate in urls[:50]:
        try:
            features, _ = analyse_url_features(candidate, protected_domains)
            url_features.append(features)
        except ValueError:
            continue

    link_brand_mismatch = any(item["brand_domain_mismatch"] for item in url_features)
    link_punycode = any(item["punycode"] for item in url_features)
    link_ip_literal = any(item["ip_literal"] for item in url_features)
    link_userinfo = any(item["userinfo_present"] for item in url_features)
    urgency_language = bool(_URGENCY_PATTERN.search(text_body))
    return {
        "spf_fail": spf_fail,
        "dkim_fail": dkim_fail,
        "dmarc_fail": dmarc_fail,
        "spf_softfail": spf_softfail,
        "reply_to_mismatch": reply_to_mismatch,
        "brand_similarity_score": brand_similarity,
        "brand_domain_mismatch": brand_mismatch,
        "url_count": len(urls),
        "attachment_count": attachment_count,
        "urgency_language": urgency_language,
        "link_brand_domain_mismatch": link_brand_mismatch,
        "link_punycode": link_punycode,
        "link_ip_literal": link_ip_literal,
        "link_userinfo_present": link_userinfo,
        "parser_defects": defects_present,
    }


class PhishingDetectionModule:
    """Explainable URL and email threat triage. All signals require human review."""

    key = ModuleKey.PHISHING
    detector_version = DETECTOR_VERSION
    supported_event_types = frozenset({EventType.PHISHING_URL, EventType.PHISHING_EMAIL})

    @staticmethod
    def _integer(attributes: dict, key: str, maximum: int = 10000) -> int | None:
        value = attributes.get(key)
        return value if type(value) is int and 0 <= value <= maximum else None

    @staticmethod
    def _boolean(attributes: dict, key: str) -> bool:
        return attributes.get(key) is True

    @staticmethod
    def _severity(score: int) -> Severity:
        if score == 0:
            return Severity.INFO
        if score < 25:
            return Severity.LOW
        if score < 50:
            return Severity.MEDIUM
        if score < 80:
            return Severity.HIGH
        return Severity.CRITICAL

    def _finding(
        self,
        event: TenantBoundEvent,
        *,
        code: str,
        severity: Severity,
        title: str,
        explanation: str,
    ) -> DetectionFinding:
        return DetectionFinding(
            code=code,
            severity=severity,
            title=title,
            explanation=explanation,
            evidence_refs=(f"event:{event.event.event_id}",),
        )

    def analyse(self, event: TenantBoundEvent, context: TenantContext) -> DetectionResult:
        trusted = require_permission(Permission.EVENT_ANALYSE, context)
        if event.tenant_id != trusted.tenant_id:
            raise TenantContextError("Event tenant does not match authenticated tenant context")
        if event.event.event_type not in self.supported_event_types:
            raise ValueError(f"Phishing module does not support {event.event.event_type.value}")

        attrs = event.event.attributes
        findings: list[DetectionFinding] = []
        score = 0
        if event.event.event_type == EventType.PHISHING_URL:
            if self._boolean(attrs, "userinfo_present"):
                score += 25
                findings.append(self._finding(
                    event, code="PHISH_URL_USERINFO_TRICK", severity=Severity.HIGH,
                    title="URL contains embedded user information",
                    explanation="The URL authority contains user information before the hostname, a pattern sometimes used to disguise the actual destination.",
                ))
            if self._boolean(attrs, "ip_literal"):
                score += 20
                findings.append(self._finding(
                    event, code="PHISH_URL_IP_LITERAL", severity=Severity.MEDIUM,
                    title="URL uses an IP address instead of a hostname",
                    explanation="The destination is expressed as an IP literal. Confirm that this is expected for the sender and service.",
                ))
            if self._boolean(attrs, "non_public_ip_literal"):
                score += 15
                findings.append(self._finding(
                    event, code="PHISH_URL_NON_PUBLIC_IP", severity=Severity.HIGH,
                    title="URL points to a non-public IP address",
                    explanation="The URL contains a private, loopback, link-local or otherwise non-global IP literal. FraudShield did not connect to it.",
                ))
            if self._boolean(attrs, "punycode"):
                score += 18
                findings.append(self._finding(
                    event, code="PHISH_URL_PUNYCODE", severity=Severity.MEDIUM,
                    title="URL hostname uses Punycode encoding",
                    explanation="The hostname contains an IDNA Punycode label. Review for visually-confusable characters and brand impersonation.",
                ))
            if self._boolean(attrs, "unusual_port"):
                score += 12
                findings.append(self._finding(
                    event, code="PHISH_URL_UNUSUAL_PORT", severity=Severity.LOW,
                    title="URL uses a non-standard web port",
                    explanation="The URL uses a port other than the normal HTTP or HTTPS port.",
                ))
            if not self._boolean(attrs, "https"):
                score += 5
                findings.append(self._finding(
                    event, code="PHISH_URL_NO_HTTPS", severity=Severity.LOW,
                    title="URL does not use HTTPS",
                    explanation="The link uses HTTP rather than HTTPS. This is a weak signal and does not by itself establish that the destination is malicious.",
                ))
            depth = self._integer(attrs, "subdomain_depth", 20) or 0
            if depth >= 4:
                score += 10
                findings.append(self._finding(
                    event, code="PHISH_URL_DEEP_SUBDOMAINS", severity=Severity.LOW,
                    title="URL contains multiple nested subdomains",
                    explanation=f"The hostname contains {depth} subdomain levels. Check whether the visible name could mislead a reader.",
                ))
            similarity = self._integer(attrs, "brand_similarity_score", 100) or 0
            if self._boolean(attrs, "brand_domain_mismatch") and similarity >= 76:
                score += 35
                findings.append(self._finding(
                    event, code="PHISH_URL_BRAND_LOOKALIKE", severity=Severity.HIGH,
                    title="Hostname resembles a protected organisation's domain",
                    explanation=f"The hostname's label similarity score is {similarity}/100 against a tenant-configured protected domain, but the hostname is not that protected domain.",
                ))
            path_terms = self._integer(attrs, "suspicious_path_term_count", 20) or 0
            if path_terms >= 2:
                score += 8
                findings.append(self._finding(
                    event, code="PHISH_URL_CREDENTIAL_PATH", severity=Severity.LOW,
                    title="URL path contains account-verification language",
                    explanation=f"The URL path contains {path_terms} terms commonly used in sign-in or verification journeys. Review the destination and business context.",
                ))
        else:
            auth_failures = sum(
                self._boolean(attrs, key) for key in ("spf_fail", "dkim_fail", "dmarc_fail")
            )
            if self._boolean(attrs, "spf_fail"):
                score += 15
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_SPF_FAIL", severity=Severity.MEDIUM,
                    title="Email SPF authentication reports failure",
                    explanation="The supplied Authentication-Results header reports SPF failure. Validate the message using trusted receiving-system headers.",
                ))
            if self._boolean(attrs, "dkim_fail"):
                score += 15
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_DKIM_FAIL", severity=Severity.MEDIUM,
                    title="Email DKIM authentication reports failure",
                    explanation="The supplied Authentication-Results header reports DKIM failure. Confirm that the header was added by a trusted mail receiver.",
                ))
            if self._boolean(attrs, "dmarc_fail"):
                score += 20
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_DMARC_FAIL", severity=Severity.HIGH,
                    title="Email DMARC authentication reports failure",
                    explanation="The supplied Authentication-Results header reports DMARC failure. This is a source signal, not independently verified by FraudShield.",
                ))
            if self._boolean(attrs, "reply_to_mismatch"):
                score += 22
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_REPLY_TO_MISMATCH", severity=Severity.MEDIUM,
                    title="Reply-To domain differs from sender domain",
                    explanation="The Reply-To address belongs to a different domain from the From address. Confirm whether the routing is expected.",
                ))
            similarity = self._integer(attrs, "brand_similarity_score", 100) or 0
            if self._boolean(attrs, "brand_domain_mismatch") and similarity >= 76:
                score += 30
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_BRAND_IMPERSONATION", severity=Severity.HIGH,
                    title="Sender or embedded link resembles a protected brand",
                    explanation=f"A sender or embedded link resembles a tenant-configured protected domain (similarity {similarity}/100) without matching the protected hostname.",
                ))
            if self._boolean(attrs, "link_brand_domain_mismatch"):
                score += 18
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_LOOKALIKE_LINK", severity=Severity.HIGH,
                    title="Email contains a brand-lookalike link",
                    explanation="At least one extracted plain-text link resembles a tenant-protected domain but is not that domain. Links were inspected as strings and were not fetched.",
                ))
            if self._boolean(attrs, "link_punycode") or self._boolean(attrs, "link_ip_literal") or self._boolean(attrs, "link_userinfo_present"):
                score += 15
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_SUSPICIOUS_LINK_STRUCTURE", severity=Severity.MEDIUM,
                    title="Email contains a structurally suspicious link",
                    explanation="At least one extracted link uses Punycode, an IP-literal hostname or embedded user information. No link was opened.",
                ))
            url_count = self._integer(attrs, "url_count", 1000) or 0
            if url_count >= 5:
                score += 8
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_MANY_LINKS", severity=Severity.LOW,
                    title="Email contains multiple links",
                    explanation=f"{url_count} HTTP or HTTPS links were found in the plain-text body. Review them before opening.",
                ))
            attachment_count = self._integer(attrs, "attachment_count", 100) or 0
            if attachment_count:
                score += 5
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_HAS_ATTACHMENTS", severity=Severity.LOW,
                    title="Email contains attachments",
                    explanation=f"{attachment_count} attachment part(s) were detected by metadata only. FraudShield did not extract or execute them.",
                ))
            if self._boolean(attrs, "urgency_language"):
                score += 10
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_URGENCY_LANGUAGE", severity=Severity.LOW,
                    title="Email uses urgent account or payment language",
                    explanation="The plain-text body contains urgency or account-pressure wording. This signal is common in legitimate and malicious messages alike.",
                ))
            if self._boolean(attrs, "spf_softfail"):
                score += 5
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_SPF_SOFTFAIL", severity=Severity.LOW,
                    title="Email SPF result is softfail",
                    explanation="The supplied Authentication-Results header reports SPF softfail. Treat it as a weak signal and verify source-header trust.",
                ))
            if self._boolean(attrs, "parser_defects"):
                score += 3
                findings.append(self._finding(
                    event, code="PHISH_EMAIL_MALFORMED_MIME", severity=Severity.LOW,
                    title="Email contains MIME parsing defects",
                    explanation="The email parser reported structural defects. Malformed messages can be legitimate; inspect safely.",
                ))

        score = min(score, 100)
        severity = self._severity(score)
        explanation = (
            f"Phishing rules {self.detector_version} assigned an operational priority score "
            f"of {score}/100 ({severity.value}). This is a triage signal, not a verdict that "
            "a URL, sender or email is malicious. All links and attachments remain unopened."
        )
        if event.event.event_type == EventType.PHISHING_EMAIL and self._boolean(attrs, "spf_fail"):
            explanation += " Authentication results are parsed from the submitted message and are not cryptographically verified by FraudShield."
        return DetectionResult(
            module=self.key,
            event_id=str(event.event.event_id),
            detector_version=self.detector_version,
            priority_score=score,
            severity=severity,
            findings=tuple(findings),
            explanation=explanation,
            needs_human_review=True,
        )
