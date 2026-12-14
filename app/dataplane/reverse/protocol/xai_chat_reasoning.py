"""Reasoning normalization and aggregation for XAI app-chat streams."""

from __future__ import annotations

import re
from typing import Any

from ._reasoning_text import _ReasoningTextMixin, ReasoningEvent  # noqa: F401

class ReasoningAggregator(_ReasoningTextMixin):
    """Normalize raw stream fragments into enterprise-style reasoning output."""

    __slots__ = (
        "_language",
        "_en_votes",
        "_zh_votes",
        "_agent_search_started",
        "_emitted_keys",
        "_seen_tracks",
        "_seen_findings",
        "_pending_events",
        "_section_started",
        "_track_best_level",
        "_track_emit_counts",
    )

    def __init__(self) -> None:
        self._language: str | None = None
        self._en_votes = 0
        self._zh_votes = 0
        self._agent_search_started = False
        self._emitted_keys: set[str] = set()
        self._seen_tracks: set[str] = set()
        self._seen_findings: set[str] = set()
        self._pending_events: list[ReasoningEvent] = []
        self._section_started: set[str] = set()
        self._track_best_level: dict[tuple[str, str], int] = {}
        self._track_emit_counts: dict[tuple[str, str], int] = {}

    def on_thinking(
        self,
        token: str,
        *,
        tag: str | None,
        rollout: str | None,
        step_id: int | None,
    ) -> list[str]:
        self._observe_language(token)
        tag_name = str(tag or "").strip()
        text = str(token or "").strip()
        if not text:
            return []

        if tag_name == "header":
            event = self._normalize_header(text, step_id=step_id)
            return self._dispatch(event) if event else []

        if tag_name == "summary":
            event = self._normalize_summary(text, step_id=step_id)
            return self._dispatch(event) if event else []

        event = self._normalize_summary(text, step_id=step_id)
        return self._dispatch(event) if event else []

    def on_tool_usage(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        rollout: str | None,
        step_id: int | None,
    ) -> list[str]:
        lines: list[str] = []
        self._observe_language(str(args.get("query") or args.get("message") or args.get("instructions") or ""))

        if tool_name == "web_search":
            query = str(args.get("query") or args.get("q") or "").strip()
            if not query:
                return []
            if str(rollout or "").startswith("Agent") and not self._agent_search_started:
                self._agent_search_started = True
                lines.extend(self._dispatch(ReasoningEvent(
                    "scope",
                    self._localized_line("agents_started"),
                    dedupe_key="scope:agents_started",
                )))
            track = self._infer_track(query)
            if not track:
                return lines
            lines.extend(self._dispatch(ReasoningEvent(
                "scope",
                self._localized_track_line(track),
                track=track,
                evidence_level=1,
                dedupe_key=f"scope:web:{track}",
            )))
            return lines

        if tool_name in {"x_search", "x_keyword_search", "x_semantic_search"}:
            query = str(args.get("query") or "").strip()
            track = self._infer_track(query)
            if not track:
                return []
            return self._dispatch(ReasoningEvent(
                "evidence",
                self._localized_social_line(track),
                track=track,
                evidence_level=2,
                dedupe_key=f"evidence:social:{track}",
            ))

        if tool_name == "browse_page":
            url = str(args.get("url") or "").strip()
            source_kind, track = self._classify_page_source(url, args)
            if not source_kind:
                return []
            return self._dispatch(ReasoningEvent(
                "evidence",
                self._localized_browse_line(source_kind, track),
                track=track or source_kind,
                evidence_level=4 if source_kind in {"official", "product"} else 3,
                dedupe_key=f"evidence:browse:{source_kind}:{track or ''}",
            ))

        if tool_name in {"search_images", "image_search"}:
            description = str(args.get("image_description") or args.get("imageDescription") or "").strip()
            if not description:
                return []
            topic = self._classify_image_topic(description)
            if not topic:
                return []
            return self._dispatch(ReasoningEvent(
                "scope",
                self._localized_image_line(topic),
                track="visual_assets",
                evidence_level=1,
                dedupe_key=f"scope:image:{topic}",
            ))

        if tool_name == "chatroom_send":
            message = str(args.get("message") or "").strip()
            if not message:
                return []
            lines = []
            for section, text, track, level in self._extract_report_events(message):
                lines.extend(self._dispatch(ReasoningEvent(
                    section,
                    text,
                    track=track,
                    evidence_level=level,
                    dedupe_key=f"{section}:report:{track}:{self._normalize_key(text)}",
                )))
            return lines

        if tool_name == "code_execution":
            return self._dispatch(ReasoningEvent(
                "evidence",
                self._localized_line("code_execution"),
                dedupe_key="evidence:code_execution",
            ))

        return []

    def finalize(self) -> list[str]:
        if not self._pending_events:
            return []
        if self._language is None:
            self._language = "en" if self._en_votes > 0 and self._zh_votes == 0 else "zh"
        return self._flush_pending()

    def _normalize_summary(self, text: str, *, step_id: int | None) -> ReasoningEvent | None:
        summary = text.lstrip("- ").strip()
        if not summary:
            return None
        if summary.startswith(("建议搜索", "正在调用工具搜索")):
            return None

        track = self._infer_track(summary)
        if self._looks_like_progress(summary):
            section = "evidence" if self._looks_like_verification(summary) else "scope"
            return ReasoningEvent(section, self._to_bullet_text(summary), track=track, evidence_level=2 if section == "evidence" else 1, dedupe_key=f"{section}:summary:{self._normalize_key(summary)}")

        if self._looks_like_finding(summary):
            if self._is_unconfirmed_signal(summary):
                return ReasoningEvent("evidence", self._to_bullet_text(summary), track=track, evidence_level=2, dedupe_key=f"evidence:summary:{self._normalize_key(summary)}")
            if not self._agent_search_started and (step_id or 0) <= 1:
                return ReasoningEvent("understanding", self._to_bullet_text(summary), track=track, evidence_level=2, dedupe_key=f"understanding:summary:{self._normalize_key(summary)}")
            return ReasoningEvent("finding", self._to_bullet_text(summary), track=track, evidence_level=3, dedupe_key=f"finding:summary:{self._normalize_key(summary)}")

        section = "understanding" if (step_id or 0) <= 1 else "scope"
        return ReasoningEvent(section, self._to_bullet_text(summary), track=track, evidence_level=1, dedupe_key=f"{section}:summary:{self._normalize_key(summary)}")

    def _extract_report_events(self, message: str) -> list[tuple[str, str, str, int]]:
        parts = re.split(r"(?:\n+|[。！？!?；;]+|\s+-\s+)", message.replace("\\n", "\n"))
        candidates: list[tuple[int, str]] = []
        for raw_part in parts:
            clause = self._clean_report_clause(raw_part)
            if not clause:
                continue
            if self._language == "zh" and not re.search(r"[\u4e00-\u9fff]", clause):
                continue
            if self._language == "en" and re.search(r"[\u4e00-\u9fff]", clause):
                continue
            score = self._score_report_clause(clause)
            if score <= 0:
                continue
            candidates.append((score, clause))

        candidates.sort(key=lambda item: (-item[0], len(item[1])))
        results: list[tuple[str, str, str, int]] = []
        seen_local: set[str] = set()
        seen_track_counts: dict[tuple[str, str], int] = {}
        for _, clause in candidates:
            key = self._normalize_key(clause)
            if key in seen_local:
                continue
            seen_local.add(key)
            track = self._infer_track(clause)
            section = "finding" if self._looks_like_finding(clause) else "evidence"
            if self._is_unconfirmed_signal(clause):
                section = "evidence"
            track_key = (section, track or "_")
            current_track_count = seen_track_counts.get(track_key, 0)
            max_track_count = 2 if section == "finding" else 1
            if current_track_count >= max_track_count:
                continue
            seen_track_counts[track_key] = current_track_count + 1
            level = self._infer_evidence_level(clause, default=3 if section == "finding" else 2)
            results.append((section, self._to_bullet_text(clause), track, level))
            if len(results) >= 6:
                break
        results.sort(key=lambda item: (0 if item[0] == "evidence" else 1, item[2], -item[3]))
        return results

    def _dispatch(self, event: ReasoningEvent) -> list[str]:
        if self._language is None:
            self._pending_events.append(event)
            if self._zh_votes > 0:
                self._language = "zh"
            elif self._en_votes >= 3:
                self._language = "en"
            elif len(self._pending_events) < 4:
                return []
            else:
                self._language = "en"
            return self._flush_pending()

        lines: list[str] = []
        if self._pending_events:
            lines.extend(self._flush_pending())
        lines.extend(self._emit(event))
        return lines

    def _flush_pending(self) -> list[str]:
        lines: list[str] = []
        pending = self._pending_events
        self._pending_events = []
        for event in pending:
            lines.extend(self._emit(event))
        return lines

    def _emit(self, event: ReasoningEvent) -> list[str]:
        text = event.text.strip()
        if not text:
            return []
        if event.section == "scope" and ("evidence" in self._section_started or "finding" in self._section_started):
            return []
        if event.section == "evidence" and "finding" in self._section_started:
            if event.evidence_level >= 4 or event.track in {
                "latest_updates",
                "release_status",
                "official_confirmation",
                "specs_architecture",
                "v4_lite",
            }:
                promoted_key = event.dedupe_key or f"evidence:{self._normalize_key(text)}"
                event = ReasoningEvent(
                    "finding",
                    text,
                    track=event.track,
                    evidence_level=event.evidence_level,
                    dedupe_key=f"finding:promoted:{promoted_key}",
                )
            else:
                return []

        dedupe_key = event.dedupe_key or f"{event.section}:{self._normalize_key(text)}"
        if dedupe_key in self._emitted_keys:
            return []

        if event.track:
            count_key = (event.section, event.track)
            emitted_count = self._track_emit_counts.get(count_key, 0)
            max_per_track = 1 if event.section in {"scope", "evidence"} else 2
            if emitted_count >= max_per_track and not dedupe_key.endswith("agents_started"):
                return []
            best_key = (event.section, event.track)
            best_level = self._track_best_level.get(best_key, -1)
            if best_level > event.evidence_level:
                return []
            self._track_best_level[best_key] = max(best_level, event.evidence_level)
            self._track_emit_counts[count_key] = emitted_count + 1

        self._emitted_keys.add(dedupe_key)
        lines: list[str] = []
        if event.section not in self._section_started:
            self._section_started.add(event.section)
            lines.append(self._section_title(event.section) + "\n")
        lines.append(text + "\n")
        return lines

    def _observe_language(self, text: str) -> None:
        if not text:
            return
        cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text))
        en_count = len(re.findall(r"[A-Za-z]", text))
        if cjk_count >= 4 or cjk_count > max(2, en_count // 2):
            self._zh_votes += 1
            if self._language is None:
                self._language = "zh"
            return
        if en_count >= 4:
            self._en_votes += 1

__all__ = ["ReasoningAggregator", "ReasoningEvent"]
