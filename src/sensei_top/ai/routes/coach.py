"""The coach: a dated, cross-deck report over every completed Arena/MTGO
constructed match — ``/api/coach*`` (``docs/coach.md``).

``GET /api/coach`` is free and local — the evidence for the page's own
profile tables, plus every report ever written. The ``.../narrative`` routes
can't reuse ``narrative_get``/``narrative_post``: those are hardwired to a
single current row (``write_prose`` plus one stored slot a regenerate
overwrites), while a coach report is history (``ai/coach/store.py``), and its
``POST`` calls ``llm.write_report`` — the web-search entry point — and
resolves its credential through ``load_coach()`` rather than ``load()``.
What *is* shared: ``no_credential_detail()``, ``run_authored_write`` and the
paste helpers (``check_pasted_length``, ``read_pasted_prose``). ``POST``
takes an optional body picking the model from the Coach page's dropdown (one
of ``REPORT_MODELS``); left out, it writes with the configured
coach model. ``PUT`` on the same path stores an answer pasted into the card
instead, as a new row like any other report, and calls no model.

A report is for one format. ``GET /api/coach`` and the latest-report,
generate and paste routes take an optional ``format`` query parameter
(``CoachFormatParam``); omitted, they use ``api/sql.py::default_format``,
and every response says which format it used —
``docs/coach.md``, "What the coach is".
"""

from __future__ import annotations

import dataclasses
import logging
import re
import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from sensei_top import claude_config as llm_config
from sensei_top.ai import rules_notes
from sensei_top.ai.answers import PASTED_AUTHOR, coach_for
from sensei_top.ai.coach.canon import ALLOWED_DOMAINS, CANON
from sensei_top.ai.coach.evidence import (
    CoachEvidence,
    DeckLeaks,
    DeckLine,
    FieldLine,
    LeakLine,
    MatchupLine,
    Rate,
    TurningBucket,
    build_coach_evidence,
)
from sensei_top.ai.coach.narrative import (
    build_coach_prompt,
    cited_ids,
    clean_report,
    split_headline,
    web_sources,
)
from sensei_top.ai.coach.store import (
    CoachReport,
    latest_coach_report,
    list_coach_reports,
    read_coach_report,
    write_coach_report,
)
from sensei_top.ai.llm import client as llm_client
from sensei_top.ai.routes.narrative import (
    check_pasted_length,
    no_credential_detail,
    read_pasted_prose,
    run_authored_write,
)
from sensei_top.api.deps import Conn, WritableConn
from sensei_top.api.models.coach import (
    CoachEvidenceModel,
    CoachGenerateRequest,
    CoachModelOption,
    CoachNarrativeResponse,
    CoachReportSummary,
    CoachResponse,
    CoachSource,
    DeckLeaksOut,
    DeckLineOut,
    FieldLineOut,
    LeakLineOut,
    MatchupLineOut,
    RateModel,
    TurningBucketOut,
)
from sensei_top.api.models.common import PastedAnswerIn, RulesNoteOut
from sensei_top.api.models.metagame import FormatName
from sensei_top.api.progress import progress_reporter
from sensei_top.api.sql import _shared_report_cache, default_format
from sensei_top.claude_config import REPORT_MODELS
from sensei_top.i18n import _
from sensei_top.review.leaks import MIN_SAMPLE

router = APIRouter()
log = logging.getLogger(__name__)

CoachFormatParam = Annotated[
    FormatName | None,
    Query(
        alias="format",
        description="which format the report is for; omitted, the default /api/formats reports",
    ),
]

_READING_ID_RE = re.compile(r"^R(\d+)$")
_CANON_BY_ID = {entry.id: entry for entry in CANON}


def _rate_out(rate: Rate) -> RateModel:
    return RateModel(
        wins=rate.wins, n=rate.n, rate=rate.rate,
        ci_low=rate.ci[0], ci_high=rate.ci[1], anecdotal=rate.anecdotal,
    )


def _deck_line_out(d: DeckLine) -> DeckLineOut:
    return DeckLineOut(
        label=d.label, archetype=d.archetype, matches=_rate_out(d.matches),
        g1=_rate_out(d.g1), post_board=_rate_out(d.post_board),
        on_play=_rate_out(d.on_play), on_draw=_rate_out(d.on_draw),
    )


def _matchup_line_out(m: MatchupLine) -> MatchupLineOut:
    return MatchupLineOut(archetype=m.archetype, rate=_rate_out(m.rate), variants=list(m.variants))


def _leak_line_out(leak: LeakLine) -> LeakLineOut:
    return LeakLineOut(
        code=leak.code, category=leak.category, pattern=leak.pattern,
        present=_rate_out(leak.present), absent=_rate_out(leak.absent), gap=leak.gap,
    )


def _deck_leaks_out(dl: DeckLeaks) -> DeckLeaksOut:
    return DeckLeaksOut(
        deck_label=dl.deck_label, leaks=[_leak_line_out(leak) for leak in dl.leaks],
    )


def _turning_bucket_out(bucket: TurningBucket) -> TurningBucketOut:
    return TurningBucketOut(stage=bucket.stage, severity=bucket.severity, games=bucket.games)


def _field_line_out(f: FieldLine) -> FieldLineOut:
    return FieldLineOut(
        archetype=f.archetype, variants=list(f.variants), decks=f.decks,
        share=f.share, your_rate=_rate_out(f.your_rate),
    )


def _model_option_out(model_id: str, label: str) -> CoachModelOption:
    prices = llm_client.price_per_mtok(model_id)
    long_prompt = llm_client.long_prompt_price(model_id)
    return CoachModelOption(
        id=model_id, label=label,
        input_per_mtok=prices[0] if prices is not None else None,
        output_per_mtok=prices[1] if prices is not None else None,
        long_prompt_tokens=long_prompt[0] if long_prompt is not None else None,
        long_prompt_input_per_mtok=long_prompt[1] if long_prompt is not None else None,
        long_prompt_output_per_mtok=long_prompt[2] if long_prompt is not None else None,
    )


def from_evidence(e: CoachEvidence) -> CoachEvidenceModel:
    """The explicit dataclass-to-wire-model conversion ``docs/frontend.md``'s
    contract calls for — never ``model_validate`` on a dataclass, which
    would silently start passing through a field the wire model was never
    meant to expose (``source``, ``format_population``, ``fmt``, and the
    prompt-only ``by_source``, ``examples``, ``decklists`` and
    ``format_counts``; ``CoachEvidenceModel``'s docstring says why each is
    left out)."""
    return CoachEvidenceModel(
        as_of=e.as_of, population=e.population, window_start=e.window_start,
        overall=_rate_out(e.overall), overall_games=_rate_out(e.overall_games),
        g1=_rate_out(e.g1), post_board=_rate_out(e.post_board),
        on_play=_rate_out(e.on_play), on_draw=_rate_out(e.on_draw),
        by_deck=[_deck_line_out(d) for d in e.by_deck],
        by_role={role: _rate_out(rate) for role, rate in e.by_role.items()},
        mulligans={key: _rate_out(rate) for key, rate in e.mulligans.items()},
        by_opponent=[_matchup_line_out(m) for m in e.by_opponent],
        leaks=[_leak_line_out(leak) for leak in e.leaks],
        deck_leaks=[_deck_leaks_out(dl) for dl in e.deck_leaks],
        turning_points=[_turning_bucket_out(b) for b in e.turning_points],
        field=[_field_line_out(f) for f in e.field],
        field_latest_event=e.field_latest_event,
        gaps=list(e.gaps),
    )


def _sources_out(sources: list, prose: str) -> list[CoachSource]:
    """A stored report's own ``sources_json`` (mixed: a bare reading id
    string, or a ``{url,title,cited_text}`` web-citation dict — the shape
    ``migrations/038_coach_report.sql`` documents), resolved into the
    dashboard's own contract, in that same order (stored web citations,
    then reading ids). Never raises on an entry it can't place: a reading
    id the current canon no longer carries, or a malformed item from some
    future writer, is dropped and logged at WARNING rather than failing the
    whole response — the rest of a report is still worth serving.

    Appended last: ``web_sources(prose)`` — the pages the report's own
    "## Sources" section named but ``sources_json`` never recorded, because
    the call returned no citation objects (``docs/coach.md``). Only an
    entry whose URL isn't already present above is added, so a report that
    *does* carry proper web citations one day doesn't get them doubled.
    """
    result: list[CoachSource] = []
    seen_urls: set[str] = set()
    for item in sources:
        if isinstance(item, str):
            match = _READING_ID_RE.match(item)
            entry = _CANON_BY_ID.get(int(match.group(1))) if match else None
            if entry is None:
                log.warning("coach report cited reading id %r; dropping unresolvable source", item)
                continue
            result.append(CoachSource(
                kind="reading", label=item, url=entry.url,
                title=f"{entry.author} — {entry.title}",
            ))
        elif isinstance(item, dict):
            url = item.get("url")
            if not isinstance(url, str) or not url:
                log.warning("coach report web source has no url; dropping: %r", item)
                continue
            raw_title = item.get("title")
            title = raw_title if isinstance(raw_title, str) else None
            raw_cited = item.get("cited_text")
            cited_text = raw_cited if isinstance(raw_cited, str) else None
            result.append(
                CoachSource(
                    kind="web", label=title or url, url=url, title=title, cited_text=cited_text
                )
            )
            seen_urls.add(url)
        else:
            log.warning("coach report source of type %s skipped: %r", type(item).__name__, item)

    for web in web_sources(prose):
        if web["url"] in seen_urls:
            continue
        seen_urls.add(web["url"])
        result.append(CoachSource(
            kind="web", label=web["title"] or web["url"], url=web["url"],
            title=web["title"], cited_text=web["cited_text"],
        ))
    return result


def _report_out(
    conn: sqlite3.Connection, report: CoachReport, *, prompt: str | None, stale: bool,
) -> CoachNarrativeResponse:
    """The one conversion both GET routes, the POST route and the PUT route
    build their response from — not ``narrative.py``'s ``NarrativeEnvelope``,
    which has no room for a coach report's ``id``, ``effort``, token counts
    and resolved sources. ``clean_report`` strips any narration a report's
    own call left before its first heading — stored prose keeps the narration (it lacks only
    the headline), so this runs here, the one place all four routes pass their prose through.
    The notes are resolved from this row's own stored prompt and prose, never
    the current prompt: ``coach_report`` keeps every row.
    """
    return CoachNarrativeResponse(
        status="ok",
        format=report.format,
        id=report.id,
        narrative=clean_report(report.prose),
        headline=report.headline,
        prompt=prompt,
        model=report.model,
        effort=report.effort,
        generated_at=report.generated_at,
        cost_usd=report.cost_usd,
        input_tokens=report.input_tokens,
        output_tokens=report.output_tokens,
        cache_creation_input_tokens=report.cache_creation_input_tokens,
        cache_read_input_tokens=report.cache_read_input_tokens,
        web_search_requests=report.web_search_requests,
        sources=_sources_out(report.sources, report.prose),
        stale=stale,
        notes=[
            RulesNoteOut(**note)
            for note in rules_notes.cited_notes(
                conn, report.prompt, f"{report.headline or ''}\n{report.prose}"
            )
        ],
    )


def _too_few_matches() -> HTTPException:
    """The 404 both writing routes answer with below the leak finder's
    minimum sample: there is no prompt, so nothing to write or paste."""
    return HTTPException(
        status_code=404,
        detail=_(
            "Not enough completed constructed matches yet — the coach needs at least "
            "{minimum}."
        ).format(minimum=MIN_SAMPLE),
    )


@router.get("/api/coach", response_model=CoachResponse, tags=["coach"])
def coach(
    request: Request, conn: Conn, fmt: CoachFormatParam = None, progress: str | None = None,
) -> CoachResponse:
    """The Coach tab's free half: the cross-deck evidence for its profile
    tables, built for one format, and every report ever written, of every
    format. Always a 200 — a database below the leak finder's own minimum
    sample is an ordinary state for a new install, not a server error
    (``sufficient=False``, ``evidence=None``).

    ``progress``, a UUID, has the build record its stages under it for
    ``GET /api/progress/{key}`` (``api/progress.py``); any other value is
    ignored.
    """
    fmt = fmt or default_format(conn)
    evidence = build_coach_evidence(
        conn, fmt=fmt, source="all", report_cache=_shared_report_cache(request, conn),
        progress=progress_reporter(request, progress),
    )
    reports = list_coach_reports(conn)
    cfg = llm_config.load_coach()
    return CoachResponse(
        format=fmt,
        sufficient=evidence is not None,
        evidence=from_evidence(evidence) if evidence is not None else None,
        reports=[
            CoachReportSummary(
                id=r.id, generated_at=r.generated_at, format=r.format, model=r.model,
                effort=r.effort, cost_usd=r.cost_usd,
                web_search_requests=r.web_search_requests,
            )
            for r in reports
        ],
        default_model=cfg.model if cfg is not None else None,
        models=[
            _model_option_out(model_id, label)
            for model_id, label in REPORT_MODELS.items()
        ],
    )


@router.get("/api/coach/narrative", response_model=CoachNarrativeResponse, tags=["coach"])
def coach_narrative(
    request: Request, conn: Conn, fmt: CoachFormatParam = None, progress: str | None = None,
) -> CoachNarrativeResponse:
    """The latest stored report for one format plus that format's current
    prompt, and whether the two have drifted apart. Same three-state
    posture as every other ``GET .../narrative`` route: 'nothing to report
    on yet' and 'nothing written yet' are both ordinary outcomes for an
    opt-in feature. Only a report of the same format is ever the latest
    one here, so another format's report can never read as current.

    ``progress``: as for ``GET /api/coach``. The ``POST`` and ``PUT`` on
    this path take none.
    """
    fmt = fmt or default_format(conn)
    p = build_coach_prompt(
        conn, fmt=fmt, report_cache=_shared_report_cache(request, conn),
        progress=progress_reporter(request, progress),
    )
    latest = latest_coach_report(conn, fmt)
    if latest is not None:
        stale = p is not None and latest.context_hash != p.context_hash
        return _report_out(conn, latest, prompt=p.copied if p is not None else None, stale=stale)
    if p is not None:
        return CoachNarrativeResponse(status="prompt", format=fmt, prompt=p.copied)
    return CoachNarrativeResponse(status="no_report", format=fmt)


@router.get(
    "/api/coach/narrative/{report_id}", response_model=CoachNarrativeResponse, tags=["coach"]
)
def coach_narrative_by_id(report_id: int, conn: Conn) -> CoachNarrativeResponse:
    """One past report exactly as it was written — its own stored prompt,
    never a freshly rebuilt one, and ``stale`` is always False: staleness
    only means something for the latest report, since an old report is
    expected to disagree with today's evidence."""
    report = read_coach_report(conn, report_id)
    if report is None:
        raise HTTPException(
            status_code=404, detail=_("No coach report with id {id}.").format(id=report_id),
        )
    return _report_out(conn, report, prompt=report.prompt, stale=False)


@router.post("/api/coach/narrative", response_model=CoachNarrativeResponse, tags=["coach"])
def generate_coach_narrative(
    request: Request,
    conn: WritableConn,
    body: CoachGenerateRequest | None = None,
    fmt: CoachFormatParam = None,
) -> CoachNarrativeResponse:
    """Write a fresh coach report with Claude and store it as a new row —
    never an upsert, since "Since your last report" reads the previous
    row's own ``metrics_json`` (``ai/coach/store.py``). The model comes from
    the Coach tab's dropdown (``body.model``, one of
    ``REPORT_MODELS``) when given, else the configured coach model
    (``load_coach()``'s own ``[claude.coach]`` override or the base
    ``[claude]`` model). Mirrors ``narrative_post``'s exact order: a bad
    model id first (422, before touching config or building anything),
    then the credential (503), then evidence (404), then the call (502 on
    failure), then the write. The report is for ``fmt`` (the ``format``
    query parameter, else ``default_format``), stored with it.
    """
    if body is not None and body.model is not None and body.model not in REPORT_MODELS:
        raise HTTPException(
            status_code=422,
            detail=_("model must be one of {models}").format(
                models=", ".join(REPORT_MODELS),
            ),
        )

    cfg = llm_config.load_coach()
    if cfg is None:
        raise HTTPException(status_code=503, detail=no_credential_detail())
    if body is not None and body.model is not None:
        cfg = dataclasses.replace(cfg, model=body.model)

    fmt = fmt or default_format(conn)
    p = build_coach_prompt(conn, fmt=fmt, report_cache=_shared_report_cache(request, conn))
    if p is None:
        raise _too_few_matches()

    try:
        completion = llm_client.write_report(
            p.prompt, cfg=cfg, label="coach", allowed_domains=list(ALLOWED_DOMAINS),
        )
    except llm_client.LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    sources: list[Any] = [
        {"url": c.url, "title": c.title, "cited_text": c.cited_text}
        for c in completion.citations
    ]
    sources.extend(cited_ids(completion.text, p.entries))

    headline, prose = split_headline(completion.text)
    new_id: list[int] = []

    def write() -> None:
        new_id.append(
            write_coach_report(
                conn,
                format=fmt,
                prose=prose, headline=headline, prompt=p.prompt, model=completion.model,
                effort=cfg.effort, sources=sources, metrics=p.metrics,
                context_hash=p.context_hash, input_tokens=completion.input_tokens,
                output_tokens=completion.output_tokens,
                web_search_requests=completion.web_search_requests,
                cost_usd=completion.cost_usd,
                cache_creation_input_tokens=completion.cache_creation_input_tokens,
                cache_read_input_tokens=completion.cache_read_input_tokens,
            )
        )

    run_authored_write(conn, write)

    stored = read_coach_report(conn, new_id[0])
    assert stored is not None
    return _report_out(conn, stored, prompt=p.prompt, stale=False)


@router.put("/api/coach/narrative", response_model=CoachNarrativeResponse, tags=["coach"])
def paste_coach_narrative(
    request: Request,
    body: PastedAnswerIn,
    conn: WritableConn,
    fmt: CoachFormatParam = None,
) -> CoachNarrativeResponse:
    """Store an answer pasted into the Coach card as a new report for
    ``fmt`` (the ``format`` query parameter, else ``default_format``, as for
    ``GET``) — a new row, never an upsert, like a generated report.

    Makes no model call. The answer is read through the answer contract
    (``answers.read_answer``, header required): 422 when it is another
    card's or another format's, is not JSON, or carries no prose, and
    nothing is stored; 413 over 256 KB, before anything else; 404 below the
    minimum sample, as for ``POST``. Stored with the context its header
    says it was written for (so one written for older evidence reads as
    stale), the copyable prompt and the metrics snapshot as of now, and the
    reading-list ids the prose cites; the model is the sentinel ``pasted``,
    effort, tokens, web searches and cost ``NULL``. Returns the stored
    report as ``GET`` does, with the prompt it stored (as ``POST`` returns
    the one it sent): the next ``GET``'s prompt names this report as the
    previous one.
    """
    check_pasted_length(body.answer)
    fmt = fmt or default_format(conn)
    p = build_coach_prompt(conn, fmt=fmt, report_cache=_shared_report_cache(request, conn))
    if p is None:
        raise _too_few_matches()
    answer, text = read_pasted_prose(body.answer, coach_for(fmt))
    headline, prose = split_headline(text)

    new_id: list[int] = []

    def write() -> None:
        new_id.append(
            write_coach_report(
                conn,
                format=fmt,
                prose=prose, headline=headline, prompt=p.copied, model=PASTED_AUTHOR,
                sources=list(cited_ids(text, p.entries)), metrics=p.metrics,
                context_hash=answer.context,
            )
        )

    run_authored_write(conn, write)

    stored = read_coach_report(conn, new_id[0])
    assert stored is not None
    return _report_out(
        conn, stored, prompt=p.copied, stale=stored.context_hash != p.context_hash,
    )
