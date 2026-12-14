"""Concise single-screen briefing formatter (Markdown archive + native Telegram HTML with post links)."""

from __future__ import annotations

import html
import logging
from pathlib import Path

import httpx

from src.analyzer import BaselineSynthesis, ChannelAuditItem, DailyReport
from src.config import normalize_channel_name
from src.market_data import MarketSnapshot
from src.quant_scoring import BullIgnitionScorecard, compute_bull_ignition_scorecard
from src.telegram_ingest import TelegramMessage, TelegramTelemetrySummary

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096


def _fmt_usd(value: float | None) -> str:
    if value is None:
        return "N/A"
    abs_val = abs(value)
    sign = "-" if value < 0 else ""
    if abs_val >= 1e12:
        return f"{sign}${abs_val / 1e12:.2f}T"
    if abs_val >= 1e9:
        return f"{sign}${abs_val / 1e9:.2f}B"
    if abs_val >= 1e6:
        return f"{sign}${abs_val / 1e6:.2f}M"
    if abs_val >= 1_000:
        return f"{sign}${abs_val:,.0f}"
    return f"{sign}${abs_val:,.2f}"


def _fmt_pct(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "N/A"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.{digits}f}%"


def _fmt_bps(value: float | None) -> str:
    if value is None:
        return "N/A"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.1f} bps"


def _build_post_links_md(channel: str, msgs: list[TelegramMessage]) -> str:
    """Build compact clickable Markdown post-ID links for direct 1-tap verification."""
    if not msgs:
        return ""
    ch = normalize_channel_name(channel)
    ids = sorted(m.message_id for m in msgs)
    if len(ids) <= 3:
        return ", ".join(f"[#{mid}](https://t.me/{ch}/{mid})" for mid in ids)
    return f"[#{ids[0]}](https://t.me/{ch}/{ids[0]})–[#{ids[-1]}](https://t.me/{ch}/{ids[-1]}) ({len(ids)} posts)"


def _build_post_links_html(channel: str, msgs: list[TelegramMessage]) -> str:
    """Build compact clickable HTML post-ID links for Telegram Bot API."""
    if not msgs:
        return ""
    ch = html.escape(normalize_channel_name(channel))
    ids = sorted(m.message_id for m in msgs)
    if len(ids) <= 3:
        return ", ".join(f'<a href="https://t.me/{ch}/{mid}">#{mid}</a>' for mid in ids)
    return f'<a href="https://t.me/{ch}/{ids[0]}">#{ids[0]}</a>–<a href="https://t.me/{ch}/{ids[-1]}">#{ids[-1]}</a> ({len(ids)} posts)'


def _resolve_channel_audit(
    channel: str,
    report: DailyReport,
) -> ChannelAuditItem | None:
    norm = normalize_channel_name(channel)
    for k, item in report.channel_audit.items():
        if normalize_channel_name(k).lower() == norm.lower():
            return item
    for k, text in report.channel_pulse.items():
        if normalize_channel_name(k).lower() == norm.lower() and text.strip():
            if "no posts" not in text.lower():
                return ChannelAuditItem(claim=text.strip(), verdict="Unverified channel commentary.")
    return None


def _default_one_line_action(phase: str, card: BullIgnitionScorecard, snapshot: MarketSnapshot) -> str:
    sma20 = _fmt_usd(snapshot.structure.btc_sma20)
    if phase == "Confirmed Bull Trend":
        return "Trend confirmed — ride spot positions, avoid chasing vertical spikes, trail stops on pullbacks."
    if phase == "Early Bull Ignition":
        return "Bull ignition triggered — deploy spot tranches on pullbacks while keeping leverage low."
    if phase == "Stealth Accumulation":
        return f"Not a bull run yet — ladder unleveraged spot slowly on dips, wait for {sma20} breakout with volume."
    if phase == "Capitulation / Bottoming Watch":
        if card.generational_value_zone_flag:
            return f"Deep value bottoming zone — small patient spot DCA only, zero leverage until {sma20} reclaims."
        return "Wait for seller exhaustion to settle — preserve cash, zero leverage, watch for stablecoin inflows."
    if phase == "Bull Trap / Distribution":
        return "Trap / euphoria risk — do not chase green candles; tighten risk and protect cash."
    return "Downtrend & liquidity drain active — stay mostly in cash/stables and avoid catching falling knives."


def _format_cycle_value_str(snapshot: MarketSnapshot) -> str:
    st = snapshot.structure
    bits: list[str] = []
    if st.btc_sma200w is not None:
        bits.append(f"200W SMA {_fmt_usd(st.btc_sma200w)} ({_fmt_pct(st.btc_dist_sma200w_pct, 1)})")
    if st.btc_weekly_rsi14 is not None:
        bits.append(f"W-RSI {st.btc_weekly_rsi14:.1f}")
    if st.btc_ath_drawdown_pct is not None:
        bits.append(f"ATH DD {st.btc_ath_drawdown_pct:.1f}%")
    return " · ".join(bits) if bits else "N/A"


def format_daily_report_markdown(
    report: DailyReport,
    snapshot: MarketSnapshot,
    scorecard: BullIgnitionScorecard | None = None,
    telemetry: TelegramTelemetrySummary | None = None,
    messages_by_channel: dict[str, list[TelegramMessage]] | None = None,
    prev_score: int | None = None,
) -> str:
    """Render a crisp, single-screen, zero-repetition Markdown briefing with one-liner TL;DR & post links."""
    card = scorecard or compute_bull_ignition_scorecard(snapshot, telemetry)
    m = snapshot.macro
    st = snapshot.structure
    fl = snapshot.spot_flows
    lev = snapshot.leverage
    liq = snapshot.liquidity
    br = snapshot.breadth
    sent = snapshot.sentiment

    delta_str = f" (Δ `{card.total_score - prev_score:+d}` vs prev)" if prev_score is not None else ""
    flags: list[str] = []
    if card.generational_value_zone_flag:
        flags.append("DEEP VALUE ZONE")
    if card.disbelief_rally_flag:
        flags.append("DISBELIEF RALLY")
    if card.bull_trap_risk_flag:
        flags.append("BULL-TRAP RISK")
    flag_str = f" | `{' / '.join(flags)}`" if flags else ""

    tldr = report.one_line_verdict.strip() or report.bull_run_direct_answer.strip()
    action = report.one_line_action.strip() or _default_one_line_action(report.macro_phase, card, snapshot)

    lines: list[str] = [
        f"# Daily Bull-Run Check — {report.report_date_utc}",
        "",
        "## Quick Verdict (TL;DR)",
        f"- **TL;DR:** {tldr}",
        f"- **Stance:** {action}",
        f"- **Phase:** `{report.macro_phase}` ({report.confidence_score}%){flag_str}",
        f"- **Bull-Ignition Score:** `{card.total_score} / 100`{delta_str} — Liq `{card.liquidity_pillar.score:.0f}/25` · Spot `{card.spot_structure_pillar.score:.0f}/25` · Perps `{card.derivatives_pillar.score:.0f}/20` · Breadth `{card.breadth_rotation_pillar.score:.0f}/15` · Sent `{card.contrarian_sentiment_pillar.score:.0f}/15`",
        "",
        "## Market Plumbing (Ground Truth)",
        f"- **Price & Trend:** BTC {_fmt_usd(m.btc.price_usd)} ({_fmt_pct(m.btc.change_24h_pct, 1)} 24h, {_fmt_pct(m.btc.change_7d_pct, 1)} 7d | vs 20D {_fmt_pct(st.btc_dist_sma20_pct, 1)}, vs 50D {_fmt_pct(st.btc_dist_sma50_pct, 1)}) · ETH {_fmt_usd(m.eth.price_usd)} (`ETH/BTC` {st.eth_btc_ratio if st.eth_btc_ratio is not None else 'N/A'})",
        f"- **Cycle Value:** {_format_cycle_value_str(snapshot)}",
        f"- **Spot vs Perps:** Vol `{f'{st.spot_volume_20d_ratio:.2f}x' if st.spot_volume_20d_ratio is not None else 'N/A'}` 20D · CB Prem `{_fmt_bps(fl.coinbase_premium_bps)}` · HL 8h Fund `{_fmt_pct(lev.btc.funding_rate_8h_pct, 4)}` · Basis `{_fmt_bps(lev.btc.perp_basis_bps)}` · DVOL `{lev.options.btc_dvol_index if lev.options.btc_dvol_index is not None else 'N/A'}`",
        f"- **Fiat Liquidity:** USDT+USDC {_fmt_usd(liq.fiat_stablecoin_mcap_usd)} (`{_fmt_pct(liq.fiat_stablecoin_7d_change_pct)}` 7d, Accel `{_fmt_pct(liq.fiat_stablecoin_7d_accel_pct)}`) · USDT Peg `{_fmt_bps(fl.usdt_peg_deviation_bps)}` · Fed Liq `{_fmt_pct(liq.fed_net_liquidity_4w_change_pct)}` 4w",
        f"- **Breadth & Sentiment:** Top-12 Majors Green 7d `{f'{br.majors_positive_7d_pct:.0f}%' if br.majors_positive_7d_pct is not None else 'N/A'}` ({', '.join(br.leaders_7d[:2]) if br.leaders_7d else 'N/A'}) · BTC.D `{_fmt_pct(m.btc_dominance_pct, 1)}` · F&G `{sent.fear_greed_value if sent.fear_greed_value is not None else 'N/A'}` ({sent.fear_greed_label or 'N/A'})",
        f"- **Altcoin Pulse:** {report.altcoin_pulse_summary}",
        "",
        "## Channel Audit (Tap Post ID to Verify)",
    ]

    msgs_map = {normalize_channel_name(k): v for k, v in (messages_by_channel or {}).items()}
    all_channels = list(msgs_map.keys()) or [
        normalize_channel_name(k)
        for k in (list(report.channel_audit.keys()) or list(report.channel_pulse.keys()))
        if normalize_channel_name(k).lower() != "overall"
    ]

    silent_channels: list[str] = []
    active_rendered = 0
    for ch in all_channels:
        ch_msgs = msgs_map.get(ch, [])
        audit_item = _resolve_channel_audit(ch, report)
        if not ch_msgs and audit_item is None:
            silent_channels.append(f"@{ch}")
            continue
        if msgs_map and not ch_msgs:
            silent_channels.append(f"@{ch}")
            continue

        links_md = _build_post_links_md(ch, ch_msgs)
        tel = telemetry.per_channel.get(ch) if telemetry else None
        meta_bits: list[str] = []
        if links_md:
            meta_bits.append(links_md)
        if tel and tel.views_apathy_ratio is not None:
            meta_bits.append(f"views `{tel.views_apathy_ratio:.2f}x`")
        if tel and tel.promo_spam_posts > 0:
            meta_bits.append(f"promo `{tel.promo_spam_posts}/{tel.posts_count}`")
        meta_str = f" ({' · '.join(meta_bits)})" if meta_bits else ""

        if audit_item:
            lines.append(f"- **@{ch}**{meta_str}: {audit_item.claim} → *{audit_item.verdict}*")
        else:
            lines.append(f"- **@{ch}**{meta_str}: Routine commentary; no verified catalyst.")
        active_rendered += 1

    if silent_channels:
        lines.append(f"- **Silent (0 posts):** {', '.join(silent_channels)}")
    elif active_rendered == 0:
        lines.append("- Quiet across all tracked channels today.")

    if report.manipulation_watch:
        lines.extend(["", "## Shill & Rumor Watch"])
        lines.extend(f"- {item}" for item in report.manipulation_watch[:3])

    if report.what_must_flip_for_bull_run:
        lines.extend(["", "## Triggers Needed for Bull Ignition"])
        lines.extend(f"- {item}" for item in report.what_must_flip_for_bull_run[:3])

    return "\n".join(lines).strip() + "\n"


def format_daily_report_telegram_html(
    report: DailyReport,
    snapshot: MarketSnapshot,
    scorecard: BullIgnitionScorecard | None = None,
    telemetry: TelegramTelemetrySummary | None = None,
    messages_by_channel: dict[str, list[TelegramMessage]] | None = None,
    prev_score: int | None = None,
) -> str:
    """Render a native Telegram HTML single-screen card (immune to '_' in @ProfitCircle_Official)."""
    card = scorecard or compute_bull_ignition_scorecard(snapshot, telemetry)
    m = snapshot.macro
    st = snapshot.structure
    fl = snapshot.spot_flows
    lev = snapshot.leverage
    liq = snapshot.liquidity
    br = snapshot.breadth
    sent = snapshot.sentiment
    esc = html.escape

    delta_str = f" (Δ <code>{card.total_score - prev_score:+d}</code>)" if prev_score is not None else ""
    flags: list[str] = []
    if card.generational_value_zone_flag:
        flags.append("DEEP VALUE ZONE")
    if card.disbelief_rally_flag:
        flags.append("DISBELIEF RALLY")
    if card.bull_trap_risk_flag:
        flags.append("BULL-TRAP RISK")
    flag_str = f" · <code>{esc(' / '.join(flags))}</code>" if flags else ""

    tldr = report.one_line_verdict.strip() or report.bull_run_direct_answer.strip()
    action = report.one_line_action.strip() or _default_one_line_action(report.macro_phase, card, snapshot)

    lines: list[str] = [
        f"📊 <b>Daily Bull-Run Check — {esc(report.report_date_utc)}</b>",
        "",
        f"⚡ <b>TL;DR:</b> {esc(tldr)}",
        f"🎯 <b>Stance:</b> {esc(action)}",
        f"🧭 <b>Phase:</b> <code>{esc(report.macro_phase)}</code> ({report.confidence_score}%){flag_str}",
        f"• <b>Score:</b> <code>{card.total_score}/100</code>{delta_str} (Liq <code>{card.liquidity_pillar.score:.0f}/25</code> · Spot <code>{card.spot_structure_pillar.score:.0f}/25</code> · Perps <code>{card.derivatives_pillar.score:.0f}/20</code> · Breadth <code>{card.breadth_rotation_pillar.score:.0f}/15</code> · Sent <code>{card.contrarian_sentiment_pillar.score:.0f}/15</code>)",
        "",
        "📈 <b>MARKET PLUMBING</b>",
        f"• <b>BTC:</b> <code>{_fmt_usd(m.btc.price_usd)}</code> ({_fmt_pct(m.btc.change_24h_pct, 1)} 24h | vs 20D <code>{_fmt_pct(st.btc_dist_sma20_pct, 1)}</code>, 50D <code>{_fmt_pct(st.btc_dist_sma50_pct, 1)}</code>) · <b>ETH:</b> <code>{_fmt_usd(m.eth.price_usd)}</code>",
        f"• <b>Cycle Value:</b> <code>{esc(_format_cycle_value_str(snapshot))}</code>",
        f"• <b>Spot/Perps:</b> Vol <code>{f'{st.spot_volume_20d_ratio:.2f}x' if st.spot_volume_20d_ratio is not None else 'N/A'}</code> · CB Prem <code>{_fmt_bps(fl.coinbase_premium_bps)}</code> · Fund <code>{_fmt_pct(lev.btc.funding_rate_8h_pct, 4)}</code> · Basis <code>{_fmt_bps(lev.btc.perp_basis_bps)}</code>",
        f"• <b>Liquidity:</b> USDT+USDC <code>{_fmt_usd(liq.fiat_stablecoin_mcap_usd)}</code> (7d <code>{_fmt_pct(liq.fiat_stablecoin_7d_change_pct)}</code>, Accel <code>{_fmt_pct(liq.fiat_stablecoin_7d_accel_pct)}</code>) · USDT Peg <code>{_fmt_bps(fl.usdt_peg_deviation_bps)}</code>",
        f"• <b>Breadth/Sent:</b> Top-12 Majors 7d <code>{f'{br.majors_positive_7d_pct:.0f}%' if br.majors_positive_7d_pct is not None else 'N/A'}</code> green · BTC.D <code>{_fmt_pct(m.btc_dominance_pct, 1)}</code> · F&amp;G <code>{sent.fear_greed_value if sent.fear_greed_value is not None else 'N/A'}</code>",
        f"• <b>Alts:</b> {esc(report.altcoin_pulse_summary)}",
        "",
        "📡 <b>CHANNEL AUDIT (Tap ID to Verify)</b>",
    ]

    msgs_map = {normalize_channel_name(k): v for k, v in (messages_by_channel or {}).items()}
    all_channels = list(msgs_map.keys()) or [
        normalize_channel_name(k)
        for k in (list(report.channel_audit.keys()) or list(report.channel_pulse.keys()))
        if normalize_channel_name(k).lower() != "overall"
    ]

    silent_channels: list[str] = []
    active_rendered = 0
    for ch in all_channels:
        ch_msgs = msgs_map.get(ch, [])
        audit_item = _resolve_channel_audit(ch, report)
        if not ch_msgs and audit_item is None:
            silent_channels.append(f"@{esc(ch)}")
            continue
        if msgs_map and not ch_msgs:
            silent_channels.append(f"@{esc(ch)}")
            continue

        links_html = _build_post_links_html(ch, ch_msgs)
        tel = telemetry.per_channel.get(ch) if telemetry else None
        meta_bits: list[str] = []
        if links_html:
            meta_bits.append(links_html)
        if tel and tel.views_apathy_ratio is not None:
            meta_bits.append(f"views {tel.views_apathy_ratio:.2f}x")
        if tel and tel.promo_spam_posts > 0:
            meta_bits.append(f"promo {tel.promo_spam_posts}/{tel.posts_count}")
        meta_str = f" ({' · '.join(meta_bits)})" if meta_bits else ""

        if audit_item:
            lines.append(
                f"• <b>@{esc(ch)}</b>{meta_str}: {esc(audit_item.claim)} → <i>{esc(audit_item.verdict)}</i>"
            )
        else:
            lines.append(f"• <b>@{esc(ch)}</b>{meta_str}: Routine commentary; no verified catalyst.")
        active_rendered += 1

    if silent_channels:
        lines.append(f"• <b>Silent (0 posts):</b> {', '.join(silent_channels)}")
    elif active_rendered == 0:
        lines.append("• Quiet across all tracked channels today.")

    if report.manipulation_watch:
        lines.extend(["", "🚨 <b>SHILL / RUMOR WATCH</b>"])
        for item in report.manipulation_watch[:2]:
            lines.append(f"• {esc(item)}")

    if report.what_must_flip_for_bull_run:
        lines.extend(["", "🎯 <b>TRIGGERS FOR BULL IGNITION</b>"])
        for item in report.what_must_flip_for_bull_run[:3]:
            lines.append(f"• {esc(item)}")

    return "\n".join(lines).strip()


def format_baseline_report_markdown(
    baseline: BaselineSynthesis,
    snapshot: MarketSnapshot,
    backfill_days: int,
    message_counts: dict[str, int],
    scorecard: BullIgnitionScorecard | None = None,
) -> str:
    """Render the initial 60-day backfill baseline report into Markdown."""
    card = scorecard or compute_bull_ignition_scorecard(snapshot)
    total_msgs = sum(message_counts.values())
    counts_str = ", ".join(f"@{ch}: {cnt}" for ch, cnt in message_counts.items()) or "none"

    lines: list[str] = [
        f"# Initial {backfill_days}-Day Crypto Baseline Report (v2 Whale Edition)",
        "",
        f"- **Baseline Phase:** `{baseline.baseline_phase}` (Confidence: `{baseline.confidence_score}%`)",
        f"- **Bull-Ignition Score:** `{card.total_score} / 100` (Quant Regime: `{card.quant_suggested_phase}`)",
        f"- **Messages Analyzed:** {total_msgs} ({counts_str})",
        f"- **BTC / ETH Reference:** {_fmt_usd(snapshot.macro.btc.price_usd)} / {_fmt_usd(snapshot.macro.eth.price_usd)} | BTC.D: {_fmt_pct(snapshot.macro.btc_dominance_pct)}",
        "",
        "## Executive Summary",
        baseline.executive_summary,
        "",
        "## Dominant Macro Themes",
    ]
    lines.extend(f"- {t}" for t in (baseline.macro_themes or ["None recorded."]))

    lines.extend(["", "## Active Altcoin Narratives"])
    lines.extend(f"- {n}" for n in (baseline.active_altcoin_narratives or ["None recorded."]))

    lines.extend(["", "## Recurring Shilled / High-Noise Tickers"])
    lines.extend(f"- {t}" for t in (baseline.recurring_shilled_tickers or ["None flagged."]))

    lines.extend(["", "## Channel Credibility Notes"])
    if baseline.channel_credibility_notes:
        for ch, note in baseline.channel_credibility_notes.items():
            lines.append(f"- **@{ch.lstrip('@')}:** {note}")
    else:
        lines.append("- No channel notes yet.")

    lines.extend(["", "## Key Watchpoints Going Forward"])
    lines.extend(f"- {w}" for w in (baseline.key_watchpoints or ["Monitor spot volume & pure fiat stablecoin inflows."]))

    return "\n".join(lines).strip() + "\n"


def chunk_telegram_message(text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> list[str]:
    """Split a long message into chunks strictly <= `max_length` on natural boundaries."""
    if max_length < 1:
        raise ValueError("max_length must be positive.")
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_length:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned

    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break

        window = remaining[:max_length]
        split_idx = window.rfind("\n\n")
        if split_idx < max_length // 3:
            split_idx = window.rfind("\n")
        if split_idx < max_length // 3:
            split_idx = window.rfind(" ")
        if split_idx <= 0:
            split_idx = max_length

        chunk = remaining[:split_idx].rstrip()
        if not chunk:
            chunk = remaining[:max_length]
            split_idx = max_length
        chunks.append(chunk)
        remaining = remaining[split_idx:].lstrip()

    return chunks


class TelegramNotifier:
    """Archives Markdown reports and delivers chunked notifications via Telegram Bot API."""

    def __init__(
        self,
        bot_token: str | None,
        chat_id: str | None,
        reports_dir: str | Path = "reports",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.reports_dir = Path(reports_dir)
        self._owns_client = http_client is None
        self.http_client = http_client or httpx.Client(timeout=20.0)

    def close(self) -> None:
        if self._owns_client:
            self.http_client.close()

    def __enter__(self) -> TelegramNotifier:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def archive_report(self, filename: str, markdown_content: str) -> Path:
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.reports_dir / filename
        out_path.write_text(markdown_content, encoding="utf-8")
        logger.info("Archived report to %s", out_path)
        return out_path

    def send_message(self, text: str, parse_mode: str = "Markdown") -> list[dict]:
        """Send text to Telegram in <=4,096-character chunks; fallback to plain text on HTTP 400."""
        if not self.bot_token or not self.chat_id:
            raise ValueError("TELEGRAM_TOKEN and TELEGRAM_CHAT_ID are required to send Telegram messages.")

        chunks = chunk_telegram_message(text, max_length=TELEGRAM_MAX_MESSAGE_LENGTH)
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        responses: list[dict] = []

        for idx, chunk in enumerate(chunks, start=1):
            payload: dict[str, object] = {
                "chat_id": self.chat_id,
                "text": chunk,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            }
            resp = self.http_client.post(url, json=payload)
            if resp.status_code == 400:
                logger.warning(
                    "Telegram rejected %s for chunk %d/%d; retrying as plain text.",
                    parse_mode,
                    idx,
                    len(chunks),
                )
                payload.pop("parse_mode", None)
                resp = self.http_client.post(url, json=payload)

            resp.raise_for_status()
            responses.append(resp.json())

        logger.info("Sent %d Telegram message chunk(s).", len(responses))
        return responses
