"""Workflow-kind commands: `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science`.

They run as provider turns: a multi-seat room starts a builder/verifier workflow of the same kind
(`turns.plan._plan_workflow`, `concile.workflow`), a single seat gets the command natively (Antigravity) or as
the prompt template `mandate`. Each spec's `mandate` is its kind's preamble from the workflow-kind registry
(`concile.workflow.kinds`, texts in `concile.i18n`), the single source of the preambles.
"""

from __future__ import annotations

from typing import Tuple

from concile.slash.spec import SlashCommandSpec
from concile.workflow import kinds

TEAMWORK = SlashCommandSpec(
    name="teamwork", family="workflow", execution_kind="concile", insert="/teamwork ",
    long_horizon=True,
    mandate=kinds.get("teamwork").mandate,
    help={
        "en": {"usage": "/teamwork <task>", "description": "Resumable multi-agent workflow with structured evidence and independent verifier.", "badges": ["Concile", "AGY native"]},
        "zh-TW": {"usage": "/teamwork <任務>", "description": "可續接的多代理工作流程，具結構化證據與獨立驗證者。", "badges": ["Concile", "AGY 原生"]},
        "de": {"usage": "/teamwork <Aufgabe>", "description": "Wiederaufnehmbarer Multi-Agenten-Workflow mit Belegen und unabhängigem Verifier.", "badges": ["Concile", "AGY nativ"]},
    },
)

SWARM = SlashCommandSpec(
    name="swarm", family="workflow", execution_kind="concile", insert="/swarm ",
    long_horizon=True,
    mandate=kinds.get("swarm").mandate,
    help={
        "en": {"usage": "/swarm <task>", "description": "Parallel agent swarm with named workstreams and independent verifier.", "badges": ["Concile", "AGY native"]},
        "zh-TW": {"usage": "/swarm <任務>", "description": "平行代理蜂群模式，具名分工並交叉驗證。", "badges": ["Concile", "AGY 原生"]},
        "de": {"usage": "/swarm <Aufgabe>", "description": "Paralleler Agenten-Swarm mit benannten Workern und Verifier.", "badges": ["Concile", "AGY nativ"]},
    },
)

RESEARCH = SlashCommandSpec(
    name="research", family="workflow", execution_kind="concile", insert="/research ",
    mandate=kinds.get("research").mandate,
    help={
        "en": {"usage": "/research <topic>", "description": "Evidence-backed structured research workflow with counter-findings.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/research <主題>", "description": "具實證依據與反例檢驗的結構化研究流程。", "badges": ["Concile"]},
        "de": {"usage": "/research <Thema>", "description": "Evidenzgestützter Forschungs-Workflow mit Gegenbefunden.", "badges": ["Concile"]},
    },
)

BRAINSTORM = SlashCommandSpec(
    name="brainstorm", family="workflow", execution_kind="concile", insert="/brainstorm ",
    mandate=kinds.get("brainstorm").mandate,
    help={
        "en": {"usage": "/brainstorm <topic>", "description": "Structured multi-perspective ideation workflow with trade-off synthesis.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/brainstorm <主題>", "description": "結構化多角度腦力激盪與權衡綜合流程。", "badges": ["Concile"]},
        "de": {"usage": "/brainstorm <Thema>", "description": "Strukturierte Multi-Perspektiven-Ideenentwicklung mit Abwägung.", "badges": ["Concile"]},
    },
)

LEARN = SlashCommandSpec(
    name="learn", family="workflow", execution_kind="native", insert="/learn ",
    mandate=kinds.get("learn").mandate,
    help={
        "en": {"usage": "/learn [insight]", "description": "Persist corrections or proven patterns permanently as a skill or rule.", "badges": ["AGY native", "Concile"]},
        "zh-TW": {"usage": "/learn [心得]", "description": "將修正經驗或最佳實務永久整理成 Skill 或規則。", "badges": ["AGY 原生", "Concile"]},
        "de": {"usage": "/learn [Erkenntnis]", "description": "Korrekturen oder bewährte Muster dauerhaft als Skill oder Regel festhalten.", "badges": ["AGY nativ", "Concile"]},
    },
)

ALIEN_SCIENCE = SlashCommandSpec(
    name="alien-science", family="workflow", execution_kind="concile", insert="/alien-science ",
    mandate=kinds.get("alien-science").mandate,
    help={
        "en": {"usage": "/alien-science <problem>", "description": "Qualitative Alien-Science recombination with falsifiable hypotheses and verifier.", "badges": ["Concile"]},
        "zh-TW": {"usage": "/alien-science <問題>", "description": "質性 Alien-Science 概念重組與可證偽假設驗證流程。", "badges": ["Concile"]},
        "de": {"usage": "/alien-science <Problem>", "description": "Qualitative Alien-Science-Synthese mit falsifizierbaren Hypothesen und Verifier.", "badges": ["Concile"]},
    },
)

SPECS: Tuple[SlashCommandSpec, ...] = (TEAMWORK, SWARM, RESEARCH, BRAINSTORM, LEARN, ALIEN_SCIENCE)
