"""SPY low-premium options scanner for Streamlit.

Run with: streamlit run spy_options_streamlit.py
"""
from __future__ import annotations

from datetime import datetime, timezone
from email.message import EmailMessage
import os
import smtplib
from typing import Any

import pandas as pd
import requests
import streamlit as st
try:
    import yfinance as yf
except ModuleNotFoundError:  # Allows the app to display setup errors instead of crashing during deployment.
    yf = None


YAHOO_OPTIONS_URL = "https://query1.finance.yahoo.com/v7/finance/options/SPY"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SPYOptionsScanner/1.0)"}


st.set_page_config(page_title="SPY Options Scanner", page_icon="📈", layout="wide")
st.title("SPY Options Scanner")
st.caption("Find low-premium SPY calls and puts 7–10 days from expiration and near the current price.")


@st.cache_data(ttl=60, show_spinner=False)
def load_chain(expiration: int | None = None) -> dict[str, Any]:
    """Load Yahoo data through yfinance, which handles Yahoo's crumb/cookie flow."""
    try:
        if yf is None:
            raise ModuleNotFoundError("yfinance is not installed")
        ticker = yf.Ticker("SPY")
        expirations = tuple(ticker.options or ())
        quote = ticker.fast_info
        spot = float(quote["last_price"])
        expiration_dates = [int(datetime.strptime(item, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) for item in expirations]
        if expiration is None:
            return {"quote": {"regularMarketPrice": spot}, "expirationDates": expiration_dates}
        target = datetime.fromtimestamp(expiration, tz=timezone.utc).strftime("%Y-%m-%d")
        chain = ticker.option_chain(target)
        return {
            "quote": {"regularMarketPrice": spot},
            "options": [{"calls": chain.calls.to_dict("records"), "puts": chain.puts.to_dict("records")}],
        }
    except Exception as yfinance_error:
        # Retain the direct endpoint as a fallback for environments where yfinance is unavailable.
        if expiration is None:
            params = {}
        else:
            params = {"date": expiration}
        response = requests.get(YAHOO_OPTIONS_URL, params=params, headers=HEADERS, timeout=20)
        if response.status_code == 401:
            raise RuntimeError("Yahoo Finance denied the data request (401). yfinance also failed; try again later or configure a market-data proxy.") from yfinance_error
        response.raise_for_status()
        payload = response.json()
        result = payload.get("optionChain", {}).get("result", [])
        if not result:
            raise RuntimeError("Yahoo Finance returned no SPY option-chain data.")
        return result[0]


def dte(expiration: int) -> int:
    today = datetime.now(timezone.utc).date()
    expiry = datetime.fromtimestamp(expiration, tz=timezone.utc).date()
    return (expiry - today).days


def numeric(value: Any, default: float = 0.0) -> float:
    """Convert Yahoo numeric fields safely; Yahoo often returns NaN for sparse contracts."""
    try:
        number = float(value)
        return default if pd.isna(number) else number
    except (TypeError, ValueError):
        return default


def scan_options(min_dte: int, max_dte: int, strike_distance: float, min_premium: float, max_premium: float) -> tuple[float, pd.DataFrame, int]:
    initial = load_chain()
    spot = float(initial["quote"]["regularMarketPrice"])
    expirations = [int(ts) for ts in initial.get("expirationDates", []) if min_dte <= dte(int(ts)) <= max_dte]
    if not expirations:
        raise RuntimeError(f"No SPY expirations were found {min_dte}–{max_dte} days from today.")

    records: list[dict[str, Any]] = []
    for expiration in expirations:
        chain = load_chain(expiration)
        option_block = (chain.get("options") or [{}])[0]
        expiry_date = datetime.fromtimestamp(expiration, tz=timezone.utc).date().isoformat()
        for option_type, key in (("Call", "calls"), ("Put", "puts")):
            for contract in option_block.get(key, []):
                ask = numeric(contract.get("ask"))
                last = numeric(contract.get("lastPrice"))
                premium = ask if ask > 0 else last
                strike = numeric(contract.get("strike"))
                if abs(strike - spot) <= strike_distance and min_premium <= premium <= max_premium:
                    records.append({
                        "Type": option_type,
                        "Expiration": expiry_date,
                        "DTE": dte(expiration),
                        "Strike": strike,
                        "Premium": premium,
                        "Contract cost": premium * 100,
                        "Bid": numeric(contract.get("bid")),
                        "Ask": ask,
                        "Last": last,
                        "Volume": int(numeric(contract.get("volume"))),
                        "Open interest": int(numeric(contract.get("openInterest"))),
                        "Symbol": contract.get("contractSymbol", ""),
                    })

    frame = pd.DataFrame(records)
    if not frame.empty:
        frame = frame.sort_values(["DTE", "Strike", "Type"], ignore_index=True)
    return spot, frame, len(expirations)


def secret_or_env(name: str, default: str = "") -> str:
    """Read a value from Streamlit secrets first, then environment variables."""
    try:
        value = st.secrets.get(name, "")
    except (FileNotFoundError, KeyError):
        value = ""
    return str(value or os.getenv(name, default))


def send_notification(recipient: str, spot: float, matches: pd.DataFrame) -> None:
    host = secret_or_env("SMTP_HOST")
    port = int(secret_or_env("SMTP_PORT", "587"))
    username = secret_or_env("SMTP_USERNAME")
    password = secret_or_env("SMTP_PASSWORD")
    sender = secret_or_env("SMTP_FROM", username)
    if not all((host, username, password, sender)):
        raise RuntimeError("SMTP is not configured. Add SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD, and SMTP_FROM to Streamlit secrets or environment variables.")

    message = EmailMessage()
    message["Subject"] = f"SPY options scanner: {len(matches)} match(es)"
    message["From"] = sender
    message["To"] = recipient
    lines = [f"SPY price: ${spot:,.2f}", "", "Type | Expiration | DTE | Strike | Premium | Contract cost"]
    for row in matches.itertuples(index=False):
        lines.append(f"{row.Type} | {row.Expiration} | {row.DTE} | ${row.Strike:.2f} | ${row.Premium:.2f} | ${row.Contract_cost:.2f}")
    message.set_content("\n".join(lines))
    message.add_attachment(matches.to_csv(index=False).encode("utf-8"), maintype="text", subtype="csv", filename="spy-options-matches.csv")

    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(message)


with st.sidebar:
    st.header("Filters")
    min_dte = st.number_input("Minimum days to expiration", min_value=0, max_value=365, value=7)
    max_dte = st.number_input("Maximum days to expiration", min_value=0, max_value=365, value=10)
    strike_distance = st.number_input("Strike distance from SPY (±$)", min_value=0.0, value=20.0, step=1.0)
    min_premium = st.number_input("Minimum premium ($/share)", min_value=0.0, value=0.02, step=0.01, format="%.2f")
    max_premium = st.number_input("Maximum premium ($/share)", min_value=0.0, value=0.05, step=0.01, format="%.2f")
    scan = st.button("Scan Yahoo Finance", type="primary", use_container_width=True)
    recipient = st.text_input("Notification email", placeholder="you@example.com")
    st.caption("Yahoo quotes premiums per share. A $0.02–$0.05 premium is approximately $2–$5 per standard 100-share contract.")


if "results" not in st.session_state:
    st.info("Set your filters and click **Scan Yahoo Finance** to load the current SPY option chain.")

if scan:
    if min_dte > max_dte:
        st.error("Minimum DTE must be less than or equal to maximum DTE.")
    elif min_premium > max_premium:
        st.error("Minimum premium must be less than or equal to maximum premium.")
    else:
        try:
            with st.spinner("Loading current SPY quotes from Yahoo Finance…"):
                spot, results, expiration_count = scan_options(int(min_dte), int(max_dte), strike_distance, min_premium, max_premium)
            st.session_state.results = results
            st.session_state.spot = spot
            st.session_state.expiration_count = expiration_count
        except requests.RequestException as exc:
            st.error(f"Yahoo Finance could not be reached: {exc}. Try again shortly or use a Yahoo-compatible proxy.")
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            st.error(str(exc))


if "results" in st.session_state:
    results = st.session_state.results
    spot = st.session_state.spot
    expiration_count = st.session_state.expiration_count
    left, right = st.columns([1, 2])
    left.metric("SPY price", f"${spot:,.2f}")
    right.metric("Matches", f"{len(results)}", f"Across {expiration_count} expiration(s)")
    if results.empty:
        st.warning("No contracts match these filters. Try broadening the premium, strike, or DTE range.")
    else:
        display = results.drop(columns=["Symbol"]).copy()
        for column in ("Strike", "Premium", "Contract cost", "Bid", "Ask", "Last"):
            display[column] = display[column].map(lambda value: f"${value:,.2f}")
        st.dataframe(display, use_container_width=True, hide_index=True)
        st.download_button("Download CSV", results.to_csv(index=False), "spy-options-matches.csv", "text/csv")
        if st.button("Email option details", use_container_width=True):
            if not recipient or "@" not in recipient:
                st.error("Enter a valid notification email address in the sidebar.")
            else:
                try:
                    send_notification(recipient, spot, results)
                    st.success(f"Sent {len(results)} matching option(s) to {recipient}.")
                except (OSError, smtplib.SMTPException, ValueError, RuntimeError) as exc:
                    st.error(f"Email could not be sent: {exc}")

st.divider()
st.caption("Data source: Yahoo Finance public options endpoint. This is a screening tool, not investment advice; quotes can be delayed and premiums can change quickly.")
