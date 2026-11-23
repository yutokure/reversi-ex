"""Startup screen for the Windows and worker runtime probes."""

import argparse
import json
import os
import sys
from pathlib import Path

import pygame

from reversi_ex.ai.worker import PROBE_KINDS, ProbeKind, ProbeReply, ProbeWorker
from reversi_ex.presentation import palette

TITLE = "リバーシEX"
RUN_BUTTON = pygame.Rect(36, 268, 250, 48)
PROBE_LABELS = {
    "spawn": "Spawn probe",
    "miniracer": "MiniRacer probe",
    "generation": "Generation probe",
}


def _draw_board(surface: pygame.Surface) -> None:
    x, y, tile = 468, 88, 26
    size = 8 * tile
    pygame.draw.rect(surface, palette.BOARD, (x, y, size, size))
    pygame.draw.rect(surface, palette.BORDER, (x, y, size, size), width=1)
    for offset in range(tile, size, tile):
        pygame.draw.line(surface, palette.PANEL, (x + offset, y), (x + offset, y + size))
        pygame.draw.line(surface, palette.PANEL, (x, y + offset), (x + size, y + offset))
    for column, row in ((3, 3), (4, 3), (3, 4), (4, 4)):
        center = (x + column * tile + tile // 2, y + row * tile + tile // 2)
        if column == row:
            pygame.draw.circle(surface, palette.LIGHT_STONE, center, 10)
        else:
            pygame.draw.circle(surface, palette.DARK_STONE, center, 10)
            pygame.draw.circle(surface, palette.BORDER, center, 10, width=1)


def _status(reply: ProbeReply) -> str:
    if reply["error"] is not None:
        return reply["error"]
    if reply["result"] is not None and "value" in reply["result"]:
        return f'Result {reply["result"]["value"]}  /  PID {reply["worker_pid"]}'
    return f'Generation report received  /  PID {reply["worker_pid"]}'


def run_startup(kind: ProbeKind, report: Path | None = None) -> int:
    worker = None
    try:
        pygame.display.init()
        pygame.font.init()
        surface = pygame.display.set_mode((724, 376))
        pygame.display.set_caption(TITLE)
        japanese_font = pygame.font.match_font(("yugothic", "meiryo", "msgothic"))
        title = pygame.font.Font(japanese_font, 48).render(
            TITLE if japanese_font else "Reversi EX", True, palette.LIGHT_STONE
        )
        body = pygame.font.Font(None, 25)
        small = pygame.font.Font(None, 20)
        clock = pygame.time.Clock()
        message = "Ready to run in a separate process."
        report_data = {
            "probe": kind,
            "ui_pid": os.getpid(),
            "video_driver": pygame.display.get_driver(),
            "frozen": getattr(sys, "frozen", False),
        }
        report_error = ""
        update = {"state": "ready"}

        while True:
            for event in pygame.event.get():
                if event.type == pygame.QUIT or (
                    event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE
                ):
                    return 0
                activate = (
                    event.type == pygame.KEYDOWN and event.key in (pygame.K_RETURN, pygame.K_SPACE)
                ) or (
                    event.type == pygame.MOUSEBUTTONUP and event.button == 1
                    and RUN_BUTTON.collidepoint(event.pos)
                )
                if activate and worker is None:
                    try:
                        worker = ProbeWorker(kind)
                    except (OSError, RuntimeError) as exc:
                        message = f"Worker could not start: {exc}"
                        update = {"state": "failed", "error": message}
                    else:
                        message = f"Running in process {worker.pid}…"
                        update = {"state": "running", "worker_pid": worker.pid}

            if worker is not None and (reply := worker.poll()) is not None:
                worker.close()
                worker = None
                message = _status(reply)
                update = {"state": "failed" if reply["error"] else "finished", **reply}

            surface.fill(palette.BACKGROUND)
            surface.blit(title, (34, 38))
            pygame.draw.rect(surface, palette.PANEL, (36, 132, 396, 104), border_radius=10)
            surface.blit(body.render(PROBE_LABELS[kind], True, palette.LIGHT_STONE), (54, 150))
            surface.set_clip((54, 182, 360, 42))
            surface.blit(body.render(message, True, palette.TEXT_MUTED), (54, 182))
            surface.set_clip(None)

            focused = pygame.key.get_focused() or RUN_BUTTON.collidepoint(pygame.mouse.get_pos())
            button_border = palette.ACCENT if focused and worker is None else palette.BORDER
            pygame.draw.rect(surface, palette.PANEL, RUN_BUTTON, border_radius=8)
            pygame.draw.rect(surface, button_border, RUN_BUTTON, width=2, border_radius=8)
            label = "Run probe" if worker is None else "Probe running"
            label_surface = body.render(label, True, palette.LIGHT_STONE)
            surface.blit(label_surface, label_surface.get_rect(center=RUN_BUTTON.center))
            hint = report_error or "Enter to run   •   Esc to close"
            surface.blit(small.render(hint, True, palette.TEXT_MUTED), (36, 331))
            _draw_board(surface)
            pygame.display.flip()

            if report is not None and update is not None:
                try:
                    report.write_text(json.dumps(report_data | update, ensure_ascii=False), encoding="utf-8")
                except (OSError, TypeError, ValueError):
                    report_error = "Could not write the probe report."
                else:
                    report_error = ""
            update = None
            clock.tick(60)
    finally:
        pygame.quit()
        if worker is not None:
            worker.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Reversi EX runtime probes")
    parser.add_argument("--probe", choices=PROBE_KINDS, default="spawn")
    parser.add_argument("--probe-report", type=Path, help="Write the current probe state as JSON")
    args = parser.parse_args()
    return run_startup(args.probe, args.probe_report)
