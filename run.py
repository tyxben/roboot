#!/usr/bin/env python3
"""Roboot — personal AI agent hub.

Usage:
    python run.py              # 键盘模式
    python run.py --voice      # 语音模式
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import yaml

import arcana

# --- Tools ---
import tool_guard
from tools.shell import shell
from tools.claude_code import (
    list_sessions,
    read_session,
    send_to_session,
    create_claude_session,
)
from tools.vision import look, screenshot, enroll_face, list_faces, forget_face
from tools.soul import (
    update_self,
    remember_user,
    add_note,
    build_personality,
    summarize_sessions,
)
from tools.scheduler import schedule_reminder, list_reminders, cancel_reminder
from tools.files import read_file, write_file, edit_file
from tools.web import web_fetch, web_search
from tools.chat_search import search_chat
from tools.todos import add_todo, list_todos, complete_todo, cancel_todo

ALL_TOOLS = [
    shell,
    list_sessions,
    read_session,
    send_to_session,
    create_claude_session,
    look,
    screenshot,
    enroll_face,
    list_faces,
    forget_face,
    update_self,
    remember_user,
    add_note,
    schedule_reminder,
    list_reminders,
    cancel_reminder,
    read_file,
    write_file,
    edit_file,
    web_fetch,
    web_search,
    search_chat,
    add_todo,
    list_todos,
    complete_todo,
    cancel_todo,
]


def load_config() -> dict:
    """Load config.yaml, fall back to env vars."""
    config_path = os.path.join(os.path.dirname(__file__), "config.yaml")
    if os.path.exists(config_path):
        with open(config_path) as f:
            return yaml.safe_load(f) or {}

    # Fallback: minimal config from env vars
    return {
        "providers": {
            "deepseek": os.environ.get("DEEPSEEK_API_KEY", ""),
            "anthropic": os.environ.get("ANTHROPIC_API_KEY", ""),
            "zhipu": os.environ.get("ZHIPU_API_KEY", ""),
        },
        "default_provider": "deepseek",
        "personality": "你是 Roboot，一个友好简洁的 AI 助手。",
    }


def build_io(config: dict, voice_mode: bool):
    """Create the I/O adapter."""
    if voice_mode:
        from adapters.voice import VoiceIO

        voice_cfg = config.get("voice", {})
        return VoiceIO(
            language=voice_cfg.get("language", "zh-CN"),
            tts_voice=voice_cfg.get("tts_voice", ""),
        )
    else:
        from adapters.keyboard import KeyboardIO

        return KeyboardIO()


async def main() -> None:
    parser = argparse.ArgumentParser(description="Roboot AI Agent")
    parser.add_argument("--voice", action="store_true", help="启用语音模式")
    args = parser.parse_args()

    config = load_config()

    # Filter out empty / placeholder API keys safely
    providers = {
        k: v
        for k, v in (config.get("providers") or {}).items()
        if isinstance(v, str) and v and not v.startswith("sk-...")
    }
    if not providers:
        print("请先配置 API key:")
        print("  1. cp config.example.yaml config.yaml")
        print("  2. 填入至少一个 provider 的 API key")
        print("  或设置环境变量: DEEPSEEK_API_KEY / ANTHROPIC_API_KEY / ZHIPU_API_KEY")
        sys.exit(1)

    default_provider = config.get("default_provider", next(iter(providers)))
    budget_usd = config.get("daily_budget_usd", 5.0)
    # Build the full dynamic personality (soul.md + current-context block).
    # Channel depends on whether --voice was passed.
    channel = "voice" if args.voice else "cli"
    sessions_summary = await summarize_sessions()
    personality = build_personality(
        channel=channel, sessions_summary=sessions_summary
    )

    # Build Arcana Runtime + wire tool_guard via public confirmation_handler
    runtime = arcana.Runtime(
        providers=providers,
        tools=ALL_TOOLS,
        budget=arcana.Budget(max_cost_usd=budget_usd),
        config=arcana.RuntimeConfig(
            default_provider=default_provider,
            default_model=config.get("default_model"),
        ),
        confirmation_handler=tool_guard.confirmation_callback,
    )
    if runtime._tool_gateway is not None:
        try:
            tool_guard.set_native_tools(
                set(runtime._tool_gateway.registry.list_tools())
            )
        except Exception:
            pass

    # Build I/O
    io_adapter = build_io(config, args.voice)

    print("Roboot 已启动 (Ctrl+C 退出)")
    print(f"模型: {default_provider} | 预算: ${budget_usd}")
    if args.voice:
        print("模式: 语音")
    else:
        print("模式: 键盘 (加 --voice 启用语音)\n")

    try:
        async with runtime.chat(system_prompt=personality) as session:
            await io_adapter.speak("你好，我是 Roboot。")

            while True:
                text = await io_adapter.listen()
                if text is None:
                    continue
                if text.lower() in ("exit", "quit", "再见", "退出"):
                    await io_adapter.speak("再见！")
                    break

                response = await session.send(text)
                await io_adapter.speak(response.content)

            print(f"\n会话统计: {session.total_tokens} tokens, ${session.total_cost_usd:.4f}")
    except KeyboardInterrupt:
        print("\n再见！")
    finally:
        await runtime.close()


def cli() -> None:
    """Synchronous console-script entrypoint for `roboot`."""
    asyncio.run(main())


if __name__ == "__main__":
    cli()
