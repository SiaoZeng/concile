"""Workflow-kind commands: `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science`.

They run as provider turns: a multi-seat room starts a builder/verifier workflow of the same kind
(`turns.plan._plan_workflow`, `concile.workflows`), a single seat gets the command natively (Antigravity) or as
the prompt template `mandate`. Seam for plan task 5B (declarative workflow-kind registry): each spec's `mandate`
is the kind's preamble; once `concile/workflow/kinds.py` owns the preambles, these specs take them from there.
"""

from __future__ import annotations

from typing import Tuple

from concile.slash.spec import SlashCommandSpec

_MANDATE_TEAMWORK = (
    "TEAMWORK MODE (`/teamwork`): Decompose the task into clear workstreams, coordinate cleanly with peer "
    "participants in this room, and verify each piece rigorously."
)

TEAMWORK = SlashCommandSpec(
    name="teamwork", family="workflow", execution_kind="concile", insert="/teamwork ",
    long_horizon=True,
    mandate=_MANDATE_TEAMWORK,
    help={
        "en": {"usage": "/teamwork <task>", "description": "Resumable multi-agent workflow with structured evidence and independent verifier.", "badges": ["Concile", "AGY native"]},
        "zh-TW": {"usage": "/teamwork <任務>", "description": "可續接的多代理工作流程，具結構化證據與獨立驗證者。", "badges": ["Concile", "AGY 原生"]},
        "de": {"usage": "/teamwork <Aufgabe>", "description": "Wiederaufnehmbarer Multi-Agenten-Workflow mit Belegen und unabhängigem Verifier.", "badges": ["Concile", "AGY nativ"]},
    },
)

_MANDATE_SWARM = (
    "SWARM MODE (`/swarm`): Break the problem into parallelizable slices, delegate or execute systematically,"
    " and cross-verify results before reporting completion."
)

SWARM = SlashCommandSpec(
    name="swarm", family="workflow", execution_kind="concile", insert="/swarm ",
    long_horizon=True,
    mandate=_MANDATE_SWARM,
    help={
        "en": {"usage": "/swarm <task>", "description": "Parallel agent swarm with named workstreams and independent verifier.", "badges": ["Concile", "AGY native"]},
        "zh-TW": {"usage": "/swarm <任務>", "description": "平行代理蜂群模式，具名分工並交叉驗證。", "badges": ["Concile", "AGY 原生"]},
        "de": {"usage": "/swarm <Aufgabe>", "description": "Paralleler Agenten-Swarm mit benannten Workern und Verifier.", "badges": ["Concile", "AGY nativ"]},
    },
)

_MANDATE_RESEARCH = (
    "STRUCTURED RESEARCH MODE (`/research`): Gather primary evidence, verify claims against files/tests, "
    "explicitly record counter-findings and evidence limits."
)

RESEARCH = SlashCommandSpec(
    name="research", family="workflow", execution_kind="concile", insert="/research ",
    mandate=_MANDATE_RESEARCH,
    help={
        "en": {"usage": "/research <topic>", "description": "Evidence-backed structured research workflow with counter-findings.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/research <主題>", "description": "具實證依據與反例檢驗的結構化研究流程。", "badges": ["Concile"]},
        "de": {"usage": "/research <Thema>", "description": "Evidenzgestützter Forschungs-Workflow mit Gegenbefunden.", "badges": ["Concile"]},
    },
)

_MANDATE_BRAINSTORM = (
    "BRAINSTORM MODE (`/brainstorm`): Generate concrete alternatives, compare trade-offs explicitly, and "
    "propose testable next experiments."
)

BRAINSTORM = SlashCommandSpec(
    name="brainstorm", family="workflow", execution_kind="concile", insert="/brainstorm ",
    mandate=_MANDATE_BRAINSTORM,
    help={
        "en": {"usage": "/brainstorm <topic>", "description": "Structured multi-perspective ideation workflow with trade-off synthesis.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/brainstorm <主題>", "description": "結構化多角度腦力激盪與權衡綜合流程。", "badges": ["Concile"]},
        "de": {"usage": "/brainstorm <Thema>", "description": "Strukturierte Multi-Perspektiven-Ideenentwicklung mit Abwägung.", "badges": ["Concile"]},
    },
)

_MANDATE_LEARN = (
    "LEARN MODE (`/learn`): Distill the key correction, invariant, or workflow into a concrete, reusable rule"
    " or skill proposal with exact file locations."
)

LEARN = SlashCommandSpec(
    name="learn", family="workflow", execution_kind="native", insert="/learn ",
    mandate=_MANDATE_LEARN,
    help={
        "en": {"usage": "/learn [insight]", "description": "Persist corrections or proven patterns permanently as a skill or rule.", "badges": ["AGY native", "Concile"]},
        "zh-TW": {"usage": "/learn [心得]", "description": "將修正經驗或最佳實務永久整理成 Skill 或規則。", "badges": ["AGY 原生", "Concile"]},
        "de": {"usage": "/learn [Erkenntnis]", "description": "Korrekturen oder bewährte Muster dauerhaft als Skill oder Regel festhalten.", "badges": ["AGY nativ", "Concile"]},
    },
)

_MANDATE_ALIEN_SCIENCE = (
    "ALIEN-SCIENCE SYNTHESIS MODE (`/alien-science`): Extract reusable mechanism atoms, recombine across "
    "domains, state falsifiable hypotheses explicitly, and avoid invented scores."
)

ALIEN_SCIENCE = SlashCommandSpec(
    name="alien-science", family="workflow", execution_kind="concile", insert="/alien-science ",
    mandate=_MANDATE_ALIEN_SCIENCE,
    help={
        "en": {"usage": "/alien-science <problem>", "description": "Qualitative Alien-Science recombination with falsifiable hypotheses and verifier.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/alien-science <問題>", "description": "質性 Alien-Science 概念重組與可證偽假設驗證流程。", "badges": ["Concile"]},
        "de": {"usage": "/alien-science <Problem>", "description": "Qualitative Alien-Science-Synthese mit falsifizierbaren Hypothesen und Verifier.", "badges": ["Concile"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (TEAMWORK, SWARM, RESEARCH, BRAINSTORM, LEARN, ALIEN_SCIENCE)
