"""API keys travel as query parameters and must not reach a log."""
import io
import logging

from security import log_safety

FAKE = "k" * 32
PARAM = "api_" + "key"
URL = "https://api.example.org/fred/series?series_id=DFF&" + PARAM + "=" + FAKE + "&file_type=json"


def test_redact_covers_the_parameter_names_the_clients_use():
    assert FAKE not in log_safety.redact(URL)
    assert log_safety.redact(URL).count(PARAM + "=REDACTED") == 1
    assert log_safety.redact("x?apiKey=" + FAKE + "&limit=5") == "x?apiKey=REDACTED&limit=5"
    assert log_safety.redact("x?symbol=XYZ&token=" + FAKE) == "x?symbol=XYZ&token=REDACTED"
    assert log_safety.redact("x?function=T&apikey=" + FAKE) == "x?function=T&apikey=REDACTED"
    assert log_safety.redact("no key here: tokens=3") == "no key here: tokens=3"


def test_install_redacts_formatted_records_and_silences_request_lines():
    stream = io.StringIO()
    root = logging.getLogger()
    handler = logging.StreamHandler(stream)
    old_handlers, old_level = root.handlers[:], root.level
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    try:
        log_safety.install()
        log_safety.install()  # twice: still one filter per handler
        assert sum(isinstance(f, log_safety.RedactKeys) for f in handler.filters) == 1
        logging.info('HTTP Request: GET %s "HTTP/1.1 200 OK"', URL)
        logging.getLogger("httpx").info('HTTP Request: GET %s "HTTP/1.1 200 OK"', URL)
        logging.getLogger("httpx").warning("timeout for %s", URL)
    finally:
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
    out = stream.getvalue()
    assert FAKE not in out
    assert out.count(PARAM + "=REDACTED") == 2  # the root record and the httpx warning; httpx INFO is dropped
