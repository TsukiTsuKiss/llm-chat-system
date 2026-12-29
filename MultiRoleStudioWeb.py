#!/usr/bin/env python3
"""MultiRoleStudio Web UI."""

from __future__ import annotations

import argparse
import logging
import os
import threading
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

import gradio as gr
from gradio.processing_utils import save_bytes_to_cache

from studio.gradio_template import use_japanese_html_template
from studio.image_input import IMAGE_SUFFIXES, image_observer_choices
from studio.local_capture import CaptureCancelled, CaptureError, capture_local_region
from studio.loader import load_session_context, load_studio_config, workflow_web_search_default
from studio.validation import StudioValidationError
from studio.settings_ui import SettingsHandles, build_settings_tab
from studio.sessions_ui import SessionsHandles, build_sessions_tab
from studio.benchmark_ui import build_benchmark_tab
from studio.voice_ui import build_voice_tab
from studio.rag_ui import (
    CORPUS_PREVIEW_PLACEHOLDER,
    RAG_DISABLED_HINT,
    build_rag_ui_state,
    corpus_panel_markdown,
    list_corpus_files,
    load_studio_config_for_ui,
    rag_available_in_config,
    read_corpus_file,
    run_reindex,
    search_preview_markdown,
)
from studio.voice_timeline import mount_timeline_route
from studio.web_ui import (
    WebSession,
    audio_finished_update,
    audio_started_update,
    engine_led_html,
    handle_chat_submit,
    handle_choice,
    initial_workflow_for_org,
    last_rag_injection_preview,
    list_organizations,
    list_workflows,
    load_org_panel,
    reading_ui_toggle_update,
    silent_wav,
    stop_reading_update,
    upload_limits_from_config,
    voice_tick_update,
    workflow_available_for_org,
    workflow_dropdown_for_org,
    workflow_unavailable_note,
)
from studio.voice import DEFAULT_BASE_URL, engine_monitor, parse_voicevox_urls, register_engine_monitor
from studio.voice_engines import EngineConfigError, expand_engine_spec
from web_input_utils import (
    normalize_uploaded_files,
    stream_default_from_config,
    temperature_default_from_config,
    user_context_default_from_config,
)

VERSION = "0.18.0"

DEFAULT_ORG = os.getenv("MULTIROLESTUDIOWEB_ORG", "")
DEFAULT_PORT = int(os.getenv("MULTIROLESTUDIOWEB_PORT", "7862"))

STUDIO_WEB_CSS = """
.gradio-container footer { display: none !important; }
html.studio-windows #studio-capture-button,
html:not(.studio-windows) #studio-paste-button,
html:not(.studio-windows) #studio-clipboard-message {
  display: none !important;
}
/* 全タブ共通: すべてのボタンを水色で統一（項目名の紫チップと区別） */
.gradio-container {
  --button-primary-background-fill: #38bdf8;
  --button-primary-background-fill-hover: #0ea5e9;
  --button-primary-border-color: #0ea5e9;
  --button-primary-border-color-hover: #0284c7;
  --button-primary-text-color: white;
  --button-secondary-background-fill: #38bdf8;
  --button-secondary-background-fill-hover: #0ea5e9;
  --button-secondary-border-color: #0ea5e9;
  --button-secondary-border-color-hover: #0284c7;
  --button-secondary-text-color: white;
  --button-secondary-text-color-hover: white;
  --button-cancel-background-fill: #38bdf8;
  --button-cancel-background-fill-hover: #0ea5e9;
  --button-cancel-border-color: #0ea5e9;
  --button-cancel-border-color-hover: #0284c7;
  --button-cancel-text-color: white;
}
.studio-id-row {
  align-items: flex-end !important;
  gap: 0.5rem !important;
}
.studio-action-btn {
  flex: 0 0 auto !important;
  align-self: flex-end !important;
}
.studio-action-btn button {
  min-height: 2.25rem !important;
  height: 2.25rem !important;
  white-space: nowrap;
}
.studio-chat-column {
  min-height: 0 !important;
}
#studio-chatbot {
  max-height: calc(100dvh - 15rem) !important;
}
/* 読み上げ中の発言（JS がクラスを付ける） */
/* 参加人材の VOICEVOX クレジットは、読み上げチェックが ON のときだけ見せる */
.studio-voice-credit {
  display: none;
}
body:has(#studio-voice-cb input:checked) .studio-voice-credit {
  display: inline;
}
#studio-chatbot .message-row.studio-playing {
  position: relative;
}
#studio-chatbot .message-row.studio-playing .message {
  background: rgba(56, 189, 248, 0.18) !important;
  border-color: #38bdf8 !important;
  box-shadow: 0 0 0 2px #38bdf8;
}
#studio-chatbot .message-row.studio-playing::before {
  content: "🔊";
  position: absolute;
  right: 12px;
  top: 6px;
  z-index: 1;
}
.studio-chat-footer {
  flex: 0 0 auto !important;
}
/* セッションタブ: 狭い画面ではパネル自体もスクロールする */
#studio-session-panel {
  display: flex !important;
  flex-direction: column !important;
  box-sizing: border-box !important;
  /* タブ見出し・グローバルヘッダを除き、タブ内をほぼ全高で使う（下端 30px の余白） */
  min-height: calc(100dvh - 9rem - 30px) !important;
  height: calc(100dvh - 9rem - 30px) !important;
  max-height: calc(100dvh - 9rem - 30px) !important;
  overflow-x: hidden !important;
  overflow-y: auto !important;
}
#studio-session-panel > *:not(.studio-session-report-wrap) {
  flex: 0 0 auto !important;
}
.studio-session-report-wrap {
  flex: 1 1 0 !important;
  min-height: 160px !important;
  max-height: none !important;
  overflow-y: auto !important;
  margin: 0.25rem 0 0.5rem;
}
#studio-session-actions,
#studio-session-context-actions {
  flex: 0 0 auto !important;
}
/* セッションレポート Mermaid: ノード内文字のコントラスト確保（Gradio ダーク UI 対策） */
.studio-session-report .mermaid foreignObject,
.studio-session-report .mermaid foreignObject div,
.studio-session-report .mermaid foreignObject p,
.studio-session-report .mermaid foreignObject span {
  color: #0f172a !important;
}
.studio-session-report .mermaid .nodeLabel,
.studio-session-report .mermaid .label {
  color: #0f172a !important;
}
.studio-session-report .mermaid g.node[class*="studio-call-"] {
  cursor: pointer;
}
.studio-session-report .mermaid g.node[class*="studio-call-"]:focus {
  outline: 2px solid #38bdf8;
}
.studio-session-report[data-flow-theme="dark"] .mermaid foreignObject,
.studio-session-report[data-flow-theme="dark"] .mermaid foreignObject div,
.studio-session-report[data-flow-theme="dark"] .mermaid foreignObject p,
.studio-session-report[data-flow-theme="dark"] .mermaid foreignObject span,
.studio-session-report[data-flow-theme="dark"] .mermaid .nodeLabel,
.studio-session-report[data-flow-theme="dark"] .mermaid .label {
  color: #f8fafc !important;
}
"""

CHATBOT_MIN_HEIGHT = 200
# 初回表示でメッセージ欄・送信ボタンが viewport 内に収まる高さ（リサイズ可）
CHATBOT_DEFAULT_HEIGHT = "clamp(200px, calc(100dvh - 17rem), 560px)"

DEFAULT_MSG_PLACEHOLDER = "メッセージを入力（Enter: 送信 / Shift+Enter: 改行）"

CAPTURE_JS = r"""
(files, _marker) => {
  if (window.__studioCaptureTitle !== undefined) throw new Error('撮影中です。');
  const marker = 'MRS-CAPTURE-' + crypto.randomUUID().replaceAll('-', '');
  window.__studioCaptureTitle = document.title;
  document.title = marker;
  return [files, marker];
}
"""

CAPTURE_DONE_JS = r"""
() => {
  if (window.__studioCaptureTitle !== undefined) {
    document.title = window.__studioCaptureTitle;
    delete window.__studioCaptureTitle;
  }
}
"""


def _local_capture_request_allowed(request: gr.Request | None) -> bool:
    if request is None or request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        return False
    try:
        origin = urlsplit(request.headers.get("origin", ""))
        return (
            origin.scheme in {"http", "https"}
            and origin.hostname in {"127.0.0.1", "localhost", "::1"}
            and origin.netloc == request.headers.get("host", "")
            and not origin.path and not origin.query and not origin.fragment
        )
    except ValueError:
        return False


# Gradio の自動スクロールは使わず（autoscroll=False）、再生中の箱へのスクロールと末尾追従をここで行う。
# playing は「連番:発言番号[:開始割合:終了割合]」。利用者操作後 8 秒は動かさない。
SCROLL_TO_PLAYING_JS = """
(playing, instant = false, reset = false) => {
  const w = window;
  w.__studioPlayingVal = playing;
  // 発言欄の再描画でクラスが消えても、描画の前に付け直す（付け直しが遅れると枠が点滅する）
  w.__studioApplyPlaying = () => {
    const root = document.querySelector('#studio-chatbot');
    if (!root) return -1;
    const m = /^\\d+:(\\d*)(?::([\\d.]+):([\\d.]+))?$/.exec(w.__studioPlayingVal || '');
    const idx = m && m[1] !== '' ? Number(m[1]) : -1;
    w.__studioPlayingStart = m && m[2] !== undefined ? Number(m[2]) : 0;
    w.__studioPlayingEnd = m && m[3] !== undefined ? Number(m[3]) : 1;
    [...root.querySelectorAll('.message-row')].forEach((r, i) => r.classList.toggle('studio-playing', i === idx));
    return idx;
  };
  const watched = document.querySelector('#studio-chatbot');
  if (watched && w.__studioObsRoot !== watched) {
    w.__studioObsRoot = watched;
    new MutationObserver(() => w.__studioApplyPlaying()).observe(watched, {
      subtree: true, childList: true, attributes: true, attributeFilter: ['class'],
    });
  }
  w.__studioApplyPlaying();
  if (w.__studioRaf) {
    if (!instant) return;
    cancelAnimationFrame(w.__studioRaf);
    w.__studioRaf = 0;
  }
  w.__studioRaf = requestAnimationFrame(() => {
    w.__studioRaf = 0;
    const root = document.querySelector('#studio-chatbot');
    if (!root) return;
    const rows = [...root.querySelectorAll('.message-row')];
    const idx = w.__studioApplyPlaying();
    if (!rows.length) { w.__studioPlayingIdx = -1; return; }
    let box = rows[0].parentElement;
    while (box && !(box.scrollHeight > box.clientHeight && /(auto|scroll)/.test(getComputedStyle(box).overflowY))) {
      box = box.parentElement;
    }
    if (!box) return;
    if (!box.__studioBound) {
      box.__studioBound = true;
      box.__studioStick = true;
      box.__studioUserAt = 0;
      const touch = () => { box.__studioUserAt = Date.now(); };
      ['wheel', 'touchstart', 'pointerdown'].forEach(ev => box.addEventListener(ev, touch, { passive: true }));
      box.addEventListener('scroll', () => {
        box.__studioStick = box.scrollHeight - box.scrollTop - box.clientHeight < 100;
      });
    }
    const quiet = Date.now() - box.__studioUserAt > 8000;
    const prev = w.__studioPlayingIdx;
    w.__studioPlayingIdx = idx;
    if (reset) {
      w.__studioQueueReadingScroll(box, 0, true);
    } else if (idx >= 0) {
      if ((!instant && (idx === prev || !quiet)) || !rows[idx]) return;
      const top = box.scrollTop + rows[idx].getBoundingClientRect().top - box.getBoundingClientRect().top - 40;
      w.__studioQueueReadingScroll(box, Math.max(0, top), true);
    } else if (quiet && box.__studioStick) {
      box.scrollTo({ top: box.scrollHeight });
    }
  });
}
"""

# 再生表示（iframe）から再生中の発言の冒頭が届いたら、同じ文面のチャットの箱を強調してスクロールする。
STUDIO_HEAD = (
    "<script>\n"
    """
document.documentElement.classList.toggle(
  'studio-windows', /^win/i.test(navigator.userAgentData?.platform || navigator.platform)
);

function studioAttachClipboardImages(images) {
  const input = document.querySelector('#studio-upload-files input[type="file"]');
  if (!input) {
    alert('添付欄の準備ができていません。少し待ってから再度貼り付けてください。');
    return false;
  }
  const files = new DataTransfer();
  images.forEach((image, index) => {
    const extension = image.type === 'image/png' ? 'png' : 'jpg';
    files.items.add(new File([image], `clipboard-${Date.now()}-${index}.${extension}`, {type: image.type}));
  });
  input.files = files.files;
  input.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}

document.addEventListener('paste', (event) => {
  if (!(event.target instanceof Element) || !event.target.closest('#studio-message')) return;
  const images = [...(event.clipboardData?.items || [])]
    .filter((item) => item.kind === 'file' && ['image/png', 'image/jpeg'].includes(item.type))
    .map((item) => item.getAsFile()).filter(Boolean);
  if (!images.length) return;
  studioAttachClipboardImages(images);
  if (!event.clipboardData.types.includes('text/plain')) event.preventDefault();
});

function studioCallNode(target) {
  if (!(target instanceof Element)) return null;
  const node = target.closest('.studio-session-report .mermaid g.node');
  if (!node) return null;
  const cls = [...node.classList].find((item) => /^studio-call-[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(item));
  return cls ? [node, cls.slice('studio-call-'.length)] : null;
}

let studioCallNonce = 0;
function studioOpenCall(target) {
  const match = studioCallNode(target);
  if (!match) return false;
  const input = document.querySelector('#studio-call-navigation textarea, #studio-call-navigation input');
  if (!input) {
    alert('セッション切替の準備ができていません。');
    return true;
  }
  const value = JSON.stringify({id: match[1], nonce: ++studioCallNonce});
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), 'value')?.set;
  if (setter) setter.call(input, value);
  else input.value = value;
  input.dispatchEvent(new Event('input', {bubbles: true}));
  input.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}

document.addEventListener('click', (event) => {
  if (studioOpenCall(event.target)) event.preventDefault();
});
document.addEventListener('keydown', (event) => {
  if ((event.key === 'Enter' || event.key === ' ') && studioOpenCall(event.target)) event.preventDefault();
});

function studioMarkCallNodes() {
  document.querySelectorAll('.studio-session-report .mermaid g.node[class*="studio-call-"]').forEach((node) => {
    const match = studioCallNode(node);
    if (!match) return;
    node.setAttribute('tabindex', '0');
    node.setAttribute('role', 'link');
    node.setAttribute('aria-label', `呼び出し先セッション ${match[1]} を開く`);
  });
}
function studioWatchCallNodes() {
  new MutationObserver((changes) => {
    if (changes.some((change) =>
      (change.target instanceof Element && change.target.closest('.studio-session-report')) ||
      [...change.addedNodes].some((node) => node instanceof Element &&
        (node.matches('.studio-session-report') || node.querySelector('.studio-session-report')))
    )) studioMarkCallNodes();
  }).observe(document.body, {childList: true, subtree: true});
  studioMarkCallNodes();
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', studioWatchCallNodes, {once: true});
else studioWatchCallNodes();

document.addEventListener('click', async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest('#studio-paste-button');
  if (!button || button.disabled) return;
  const status = document.getElementById('studio-clipboard-feedback');
  const showStatus = (text) => { if (status) status.textContent = text; };
  if (!navigator.clipboard?.read) {
    showStatus('この環境ではボタンから読み取れません。メッセージ欄で Ctrl+V を使ってください。');
    return;
  }
  button.disabled = true;
  showStatus('クリップボードを読み取り中です。ブラウザーの許可表示があれば確認してください。');
  let timeout;
  try {
    const images = await Promise.race([
      navigator.clipboard.read().then(async (items) => (await Promise.all(items.map((item) => {
        const type = ['image/png', 'image/jpeg'].find((format) => item.types.includes(format));
        return type ? item.getType(type) : null;
      }))).filter(Boolean)),
      new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new DOMException('Clipboard read timed out', 'TimeoutError')), 30000);
      }),
    ]);
    if (!images.length) {
      showStatus('クリップボードに JPEG または PNG 画像がありません。');
    } else if (studioAttachClipboardImages(images)) {
      showStatus('画像を添付欄に取り込んでいます。');
    } else {
      showStatus('添付欄の準備ができていません。少し待ってから再試行してください。');
    }
  } catch (error) {
    console.error('Clipboard image import failed:', error);
    showStatus(error?.name === 'TimeoutError'
      ? '読み取りがタイムアウトしました。ブラウザーの許可を確認するか、メッセージ欄で Ctrl+V を使ってください。'
      : 'クリップボードを読み取れません。ブラウザーの許可を確認するか、メッセージ欄で Ctrl+V を使ってください。');
  } finally {
    clearTimeout(timeout);
    button.disabled = false;
  }
}, true);

const MAX_FOLLOW_SCROLL_PX_PER_SECOND = 90;
window.__studioQueueReadingScroll = (box, target, instant = false) => {
  box.__studioFollowTarget = Math.min(
    Math.max(0, target),
    Math.max(0, box.scrollHeight - box.clientHeight)
  );
  if (instant) {
    if (box.__studioFollowFrame) cancelAnimationFrame(box.__studioFollowFrame);
    box.__studioFollowFrame = 0;
    box.__studioFollowTarget = null;
    box.scrollTop = Math.min(
      Math.max(0, target),
      Math.max(0, box.scrollHeight - box.clientHeight)
    );
    return;
  }
  if (box.__studioFollowFrame) return;
  box.__studioFollowFrameAt = performance.now();
  const step = (now) => {
    box.__studioFollowFrame = 0;
    if (Date.now() - (box.__studioUserAt || 0) <= 8000) {
      box.__studioFollowTarget = null;
      return;
    }
    const target = box.__studioFollowTarget;
    if (target == null) return;
    const elapsed = Math.min(0.05, Math.max(0, (now - box.__studioFollowFrameAt) / 1000));
    box.__studioFollowFrameAt = now;
    const delta = target - box.scrollTop;
    const maxDelta = MAX_FOLLOW_SCROLL_PX_PER_SECOND * elapsed;
    if (Math.abs(delta) <= maxDelta || Math.abs(delta) < 0.5) {
      box.scrollTop = target;
      box.__studioFollowTarget = null;
      return;
    }
    box.scrollTop += Math.sign(delta) * maxDelta;
    box.__studioFollowFrame = requestAnimationFrame(step);
  };
  box.__studioFollowFrame = requestAnimationFrame(step);
};
"""
    f"window.__studioScrollToPlaying = {SCROLL_TO_PLAYING_JS};\n"
    """
window.__studioLastMatch = 0;
// 読み上げ中の発言のうち、読んでいる位置（progress: 0〜1）が見えるようにスクロールする。箇所は本文の文字数の割合で推定する
window.__studioFollowReading = (idx, progress, instant = false) => {
  const root = document.querySelector('#studio-chatbot');
  const row = root && [...root.querySelectorAll('.message-row')][idx];
  if (!row || !(progress >= 0)) return;
  let box = row.parentElement;
  while (box && !(box.scrollHeight > box.clientHeight && /(auto|scroll)/.test(getComputedStyle(box).overflowY))) {
    box = box.parentElement;
  }
  if (!box || Date.now() - (box.__studioUserAt || 0) < 8000) return;
  const walker = document.createTreeWalker(row.querySelector('.message') || row, NodeFilter.SHOW_TEXT);
  const nodes = [];
  let total = 0;
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const len = n.textContent.length;
    if (!n.textContent.trim()) continue;
    nodes.push([n, len, total]);
    total += len;
  }
  if (!total) return;
  const target = Math.min(total - 1, Math.floor(total * Math.min(1, progress)));
  const hit = nodes.find(([, len, before]) => target < before + len) || nodes[nodes.length - 1];
  const at = Math.min(hit[1] - 1, Math.max(0, target - hit[2]));
  const range = document.createRange();
  range.setStart(hit[0], at);
  range.setEnd(hit[0], at + 1);
  const rect = range.getBoundingClientRect();
  if (!rect.height) return;
  const boxRect = box.getBoundingClientRect();
  if (rect.bottom > boxRect.bottom - 80 || rect.top < boxRect.top + 20) {
    window.__studioQueueReadingScroll(box, box.scrollTop + rect.top - boxRect.top - boxRect.height * 0.3, instant);
  }
};
// このページのプレーヤーで再生中の音声の進み具合を、半秒ごとに見て追従する（音声要素は DOM に無いことがあるので play を包んで控える）
if (!HTMLMediaElement.prototype.__studioWrapped) {
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    window.__studioAudio = this;
    return play.apply(this, args);
  };
  HTMLMediaElement.prototype.__studioWrapped = true;
}
window.setInterval(() => {
  const a = window.__studioAudio;
  const idx = window.__studioPlayingIdx;
  if (!a || !(idx >= 0) || a.paused || a.ended || !(a.duration > 0)) return;
  const start = window.__studioPlayingStart ?? 0;
  const end = window.__studioPlayingEnd ?? 1;
  window.__studioFollowReading(idx, start + (end - start) * a.currentTime / a.duration);
}, 500);
window.addEventListener('message', (e) => {
  if (e.origin !== window.location.origin || !e.data) return;
  if (e.data.type === 'studio-restart') {
    window.__studioLastMatch = 0;
    window.__studioScrollToPlaying('0:', true, true);
    return;
  }
  if (e.data.type !== 'studio-playing') return;
  const rows = [...document.querySelectorAll('#studio-chatbot .message-row')];
  const norm = (s) => (s || '')
    .replace(/[*#`>]+|(^|[^0-9A-Za-z])_+|_+(?![0-9A-Za-z])|^\\s*[-・]\\s+|^\\s*\\d+\\.\\s+/gm, '$1')
    .replace(/\\[([^\\]]*)\\]\\([^)]*\\)/g, '$1')
    .replace(/https?:\\/\\/\\S+/g, '')
    .replace(/\\s+/g, '');
  const snippet = norm(e.data.snippet);
  let idx = -1;
  if (snippet) {
    const hits = rows.map((r, i) => (norm(r.textContent).includes(snippet) ? i : -1)).filter((i) => i >= 0);
    idx = hits.find((i) => i >= window.__studioLastMatch) ?? (hits.length ? hits[0] : -1);
    if (idx >= 0) window.__studioLastMatch = idx;
  }
  if (e.data.restart === true) {
    if (idx >= 0) {
      window.__studioPlayingIdx = idx;
      window.__studioScrollToPlaying('0:' + idx);
    }
    return;
  }
  const instant = e.data.instant === true;
  window.__studioScrollToPlaying('0:' + (idx >= 0 ? idx : ''), instant);
  if (idx >= 0 && typeof e.data.progress === 'number') window.__studioFollowReading(idx, e.data.progress, instant);
});
"""
    "</script>"
)


def _msg_input_update(placeholder: str = DEFAULT_MSG_PLACEHOLDER, *, clear: bool = True) -> dict:
    """clear=False のときは、入力中の文字を消さずにプレースホルダーだけ変える。"""
    if clear:
        return gr.update(value="", placeholder=placeholder)
    return gr.update(placeholder=placeholder)


def _upload_input_update(clear: bool = False) -> dict:
    return gr.update(value=None) if clear else gr.update()


def _default_org(root: Path, cli_org: str | None = None) -> str:
    orgs = list_organizations(root)
    if not orgs:
        return ""
    try:
        config = load_studio_config(root)
    except StudioValidationError:
        config = {}
    preferred = (cli_org or "").strip() or config.get("default_org") or DEFAULT_ORG
    if preferred in orgs:
        return preferred
    if "solo" in orgs:
        return "solo"
    return orgs[0]


def build_ui(
    root: Path,
    *,
    cli_org: str | None = None,
    cli_workflow: str | None = None,
    voicevox_url: str = DEFAULT_BASE_URL,
    voicevox_url_from_config: bool = False,
    mapping_profile: str | None = None,
    local_screen_capture: bool = False,
) -> gr.Blocks:
    orgs = list_organizations(root)
    try:
        studio_config = load_studio_config(root)
    except StudioValidationError:
        studio_config = {}
    default_stream = stream_default_from_config(studio_config, default_value=True)
    default_temperature = temperature_default_from_config(studio_config, default_value=0.7)
    default_user_context = user_context_default_from_config(studio_config, default_value=True)
    rag_ui = build_rag_ui_state(root)
    default_user_context_rag = rag_ui.default_rag
    rag_config_available = rag_ui.available
    initial_corpus_files = rag_ui.corpus_files
    initial_corpus_file = rag_ui.corpus_file
    default_org = _default_org(root, cli_org)
    initial_wf = initial_workflow_for_org(root, default_org or "", cli_workflow)
    if cli_workflow and initial_wf != cli_workflow:
        print(f"[WARN] --workflow '{cli_workflow}' は組織 '{default_org}' で使えません。'{initial_wf or '直接送信'}' で起動します。")
    wf_choices, default_wf = workflow_dropdown_for_org(root, default_org or "", initial_wf)
    default_web_search = workflow_web_search_default(root, default_wf)
    upload_limits = upload_limits_from_config(studio_config)

    def observer_choices(org_id: str) -> list[tuple[str, str]]:
        try:
            ctx = load_session_context(org_id, root, mapping_profile=mapping_profile)
        except StudioValidationError:
            return []
        return image_observer_choices(ctx)

    led_monitor = engine_monitor(parse_voicevox_urls(voicevox_url))
    led_monitor.start()

    def update_engine_monitor(urls):
        led_monitor.update_urls(urls)
        register_engine_monitor(urls, led_monitor)

    with gr.Blocks(title=f"MultiRoleStudio Web {VERSION}", fill_height=True, analytics_enabled=False) as demo:
        session_state = gr.State(WebSession(
            root=root,
            voicevox_url=voicevox_url,
            voicevox_url_from_config=voicevox_url_from_config,
            mapping_profile=mapping_profile,
        ))
        valid_wf_state = gr.State(default_wf)
        pending_wf_hint_state = gr.State("")

        gr.Markdown(f"# MultiRoleStudio Web `{VERSION}`")

        with gr.Tabs():
            with gr.Tab("💬 チャット"):
                with gr.Row():
                    with gr.Column(scale=1, min_width=260):
                        new_chat_btn = gr.Button("新規チャット", variant="primary")
                        org_dd = gr.Dropdown(
                            label="組織",
                            choices=orgs,
                            value=default_org if default_org in orgs else (orgs[0] if orgs else None),
                        )
                        wf_dd = gr.Dropdown(
                            label="ワークフロー",
                            choices=wf_choices,
                            value=default_wf,
                            # 選択肢の更新と前の値を含むイベントが前後しても、アプリ側で検証する。
                            allow_custom_value=True,
                        )
                        wf_note_md = gr.Markdown("")
                        stream_cb = gr.Checkbox(label="ストリーミング", value=default_stream)
                        user_context_cb = gr.Checkbox(
                            label="ユーザーコンテキスト",
                            value=default_user_context,
                        )
                        user_context_rag_cb = gr.Checkbox(
                            label="コンテキスト RAG",
                            value=default_user_context_rag,
                            interactive=rag_config_available,
                        )
                        web_search_cb = gr.Checkbox(label="ウェブ検索", value=default_web_search)
                        voice_cb = gr.Checkbox(label="読み上げ", value=False, elem_id="studio-voice-cb")
                        timing_cb = gr.Checkbox(label="タイミング表示", value=True)
                        merge_cb = gr.Checkbox(
                            label="連続メッセージを1つにまとめる",
                            value=False,
                        )
                        with gr.Accordion("RAG ツール（corpus / index）", open=False):
                            rag_panel_md = gr.Markdown(rag_ui.panel_md)
                            refresh_rag_btn = gr.Button(
                                "設定を再読込",
                                variant="secondary",
                            )
                            reindex_btn = gr.Button(
                                "index 再構築",
                                variant="secondary",
                                interactive=rag_config_available,
                            )
                            rag_status_md = gr.Markdown(rag_ui.status_hint)
                            corpus_dd = gr.Dropdown(
                                label="corpus ファイル",
                                choices=initial_corpus_files,
                                value=initial_corpus_file,
                                interactive=rag_config_available,
                            )
                            corpus_tb = gr.Textbox(
                                label="corpus プレビュー",
                                value=rag_ui.corpus_preview or CORPUS_PREVIEW_PLACEHOLDER,
                                lines=6,
                                max_lines=12,
                                interactive=False,
                            )
                            rag_query_tb = gr.Textbox(
                                label="検索プレビュー（クエリ）",
                                placeholder="例: loader E204 parity",
                                lines=1,
                            )
                            rag_search_btn = gr.Button(
                                "検索プレビュー",
                                variant="secondary",
                                interactive=rag_config_available,
                            )
                            rag_search_md = gr.Markdown("_検索結果がここに表示されます_")
                            rag_inject_md = gr.Markdown("_送信後に注入 chunk が表示されます_")
                        temp_sl = gr.Slider(
                            label="Temperature",
                            minimum=0.0,
                            maximum=2.0,
                            step=0.1,
                            value=default_temperature,
                        )
                        talents_md = gr.Markdown("**参加人材**", elem_id="studio-participants")
                    with gr.Column(scale=3, elem_classes=["studio-chat-column"]):
                        chatbot = gr.Chatbot(
                            label="チャット",
                            elem_id="studio-chatbot",
                            height=CHATBOT_DEFAULT_HEIGHT,
                            min_height=CHATBOT_MIN_HEIGHT,
                            resizable=True,
                            group_consecutive_messages=False,
                            autoscroll=False,
                        )
                        with gr.Column(elem_classes=["studio-chat-footer"]):
                            with gr.Row(visible=False) as choice_row:
                                continue_btn = gr.Button("続行 (y)", variant="primary")
                                exit_btn = gr.Button("終了 (n)", variant="primary")
                            msg_tb = gr.Textbox(
                                label="メッセージ",
                                placeholder=DEFAULT_MSG_PLACEHOLDER,
                                lines=1,
                                max_lines=6,
                                elem_id="studio-message",
                            )
                            send_btn = gr.Button("送信", variant="primary")
                            live_timing = gr.HTML("", visible=False, elem_id="studio-live-timing")
                    with gr.Column(scale=1, min_width=260):
                        status_tb = gr.Textbox(label="状態", lines=1, interactive=False)
                        upload_files = gr.File(
                            label="ファイルを会話に取り込む（テキスト / JPEG / PNG）",
                            file_count="multiple",
                            type="filepath",
                            elem_id="studio-upload-files",
                        )
                        capture_btn = gr.Button("画面を撮影", size="sm", elem_id="studio-capture-button")
                        gr.Button("画像を貼り付け", size="sm", elem_id="studio-paste-button")
                        gr.HTML('<div id="studio-clipboard-feedback" role="status" aria-live="polite"></div>',
                                elem_id="studio-clipboard-message")
                        capture_marker = gr.Textbox(visible="hidden")
                        image_observer_dd = gr.Dropdown(
                            label="画像の観察役（画像入力対応モデルを選択）",
                            choices=observer_choices(default_org) if default_org else [],
                            value=None,
                            visible=False,
                        )
                        engine_led = gr.HTML(engine_led_html(led_monitor.states()), visible=False)
                        audio_player = gr.Audio(
                            label="読み上げ",
                            type="numpy",
                            autoplay=True,
                            interactive=False,
                            visible=False,
                        )
                        playing_box = gr.Textbox(visible="hidden", elem_id="studio-playing")
                        stop_reading_btn = gr.Button("読み上げを止める", size="sm", visible=False)

            build_settings_tab(
                root,
                SettingsHandles(org_dd=org_dd, wf_dd=wf_dd, talents_md=talents_md),
                demo,
                chat_org=default_org,
                chat_workflow=default_wf,
                voicevox_url=voicevox_url,
            )

            build_sessions_tab(
                root,
                SessionsHandles(
                    session_state=session_state,
                    org_dd=org_dd,
                    wf_dd=wf_dd,
                    wf_note_md=wf_note_md,
                    chatbot=chatbot,
                    status_tb=status_tb,
                    talents_md=talents_md,
                    choice_row=choice_row,
                    valid_wf_state=valid_wf_state,
                    pending_wf_hint_state=pending_wf_hint_state,
                    stream_cb=stream_cb,
                    user_context_cb=user_context_cb,
                    user_context_rag_cb=user_context_rag_cb,
                    web_search_cb=web_search_cb,
                    voice_cb=voice_cb,
                    timing_cb=timing_cb,
                    merge_cb=merge_cb,
                    temp_sl=temp_sl,
                ),
                demo,
            )

            build_benchmark_tab(root, demo)
            build_voice_tab(
                root,
                led_monitor.states,
                demo,
                config_is_active=voicevox_url_from_config,
                on_engines_changed=update_engine_monitor if voicevox_url_from_config else None,
            )

        def on_org_change(
            org_id: str,
            workflow_value: str,
        ) -> tuple[dict, str, str, str, str, dict]:
            choices, value = workflow_dropdown_for_org(root, org_id or "", workflow_value)
            talents = load_org_panel(root, org_id, value, mapping_profile)[0]
            web_search = workflow_web_search_default(root, value)
            return gr.update(choices=choices, value=value), talents, value, "", "", gr.update(value=web_search)

        def on_wf_change(
            org_id: str,
            workflow_value: str,
            last_valid_wf: str,
            pending_hint: str,
            session: WebSession,
        ) -> tuple[dict, dict | str, str, str, str]:
            if workflow_value and (
                workflow_value not in list_workflows(root)
                or not workflow_available_for_org(root, org_id or "", workflow_value)
            ):
                revert = last_valid_wf
                if revert and (
                    revert not in list_workflows(root)
                    or not workflow_available_for_org(root, org_id or "", revert)
                ):
                    _, revert = workflow_dropdown_for_org(root, org_id or "", "")
                note = (
                    workflow_unavailable_note(root, org_id or "", workflow_value)
                    if workflow_value in list_workflows(root)
                    else f"**⚠️ ワークフロー `{workflow_value}` は存在しません。**"
                )
                return gr.update(value=revert), gr.update(), revert, note, note

            if (
                session.engine is not None
                and session.org_id == org_id
                and session.workflow_id == (workflow_value or None)
                and session.participant_entry
            ):
                talents = session.participants_markdown()
            else:
                talents = load_org_panel(root, org_id, workflow_value, mapping_profile)[0]
            return gr.update(), talents, workflow_value, "", ""

        def on_wf_input(org_id: str, workflow_value: str) -> dict:
            _, resolved = workflow_dropdown_for_org(root, org_id or "", workflow_value)
            return gr.update(value=workflow_web_search_default(root, resolved))

        def on_observer_org_change(org_id: str) -> dict:
            return gr.update(choices=observer_choices(org_id), value=None)

        def on_new_chat(session: WebSession, org_id: str, workflow_value: str):
            summary = session.reset_chat()
            status = "新規チャットを開始しました"
            if summary:
                status = f"{status}\n{summary}"
            return (
                [],
                session,
                status,
                gr.update(visible=False),
                _msg_input_update(),
                _upload_input_update(True),
                last_rag_injection_preview(session),
                gr.update(value=silent_wav()),
                "",
                gr.update(value="", visible=False),
                load_org_panel(root, org_id, workflow_value, mapping_profile)[0],
            )

        def on_submit(
            session: WebSession,
            user_text: str,
            org_id: str,
            workflow_value: str,
            stream: bool,
            temperature: float,
            user_context: bool,
            user_context_rag: bool,
            files,
            web_search: bool,
            voice: bool,
            timing: bool,
            merge: bool,
            image_observer: str | None = None,
        ):
            try:
                choices, _ = workflow_dropdown_for_org(root, org_id or "", "")
                if (workflow_value or "") not in {value for _, value in choices}:
                    yield (
                        session.renderer.copy_messages(),
                        session,
                        "選択中のワークフローはこの組織では使えません。選び直してください。",
                        gr.update(),
                        _msg_input_update(),
                        _upload_input_update(),
                        gr.update(),
                        gr.update(),
                    )
                    return
                session.ui_settings = {
                    "stream": stream,
                    "user_context": user_context,
                    "user_context_rag": user_context_rag,
                    "web_search": web_search,
                    "voice": voice,
                    "timing": timing,
                    "merge": merge,
                }
                first = True
                for messages, status, show_choice, placeholder, clear_upload in handle_chat_submit(
                    session,
                    user_text,
                    org_id=org_id,
                    workflow_value=workflow_value,
                    stream=stream,
                    temperature=temperature,
                    user_context=user_context,
                    user_context_rag=user_context_rag,
                    files=files,
                    upload_limits=upload_limits,
                    web_search=bool(web_search),
                    voice=bool(voice),
                    image_observer=image_observer,
                ):
                    yield (
                        messages,
                        session,
                        status,
                        gr.update(visible=show_choice),
                        _msg_input_update(placeholder, clear=first and clear_upload),
                        _upload_input_update(clear_upload),
                        last_rag_injection_preview(session),
                        session.participants_update(),
                    )
                    if clear_upload:
                        first = False
            except StudioValidationError as exc:
                yield (
                    session.renderer.copy_messages(),
                    session,
                    exc.format_all(),
                    gr.update(visible=False),
                    _msg_input_update(),
                    _upload_input_update(),
                    gr.update(),
                    session.participants_update(),
                )

        def on_choice(session: WebSession, choice: str):
            result = handle_choice(session, choice)
            first = True
            if isinstance(result, tuple):
                messages, status, show_choice, placeholder, clear_upload = result
                yield (
                    messages,
                    session,
                    status,
                    gr.update(visible=show_choice),
                    _msg_input_update(placeholder),
                    _upload_input_update(clear_upload),
                    last_rag_injection_preview(session),
                    session.participants_update(),
                )
                return
            for messages, status, show_choice, placeholder, clear_upload in result:
                yield (
                    messages,
                    session,
                    status,
                    gr.update(visible=show_choice),
                    _msg_input_update(placeholder, clear=first),
                    _upload_input_update(clear_upload),
                    last_rag_injection_preview(session),
                    session.participants_update(),
                )
                first = False

        def sync_chat_prefs(
            session: WebSession,
            stream: bool,
            user_context: bool,
            user_context_rag: bool,
            temperature: float,
        ):
            session.stream = True if stream is None else stream
            session.user_context = True if user_context is None else user_context
            session.user_context_rag = True if user_context_rag is None else user_context_rag
            session.temperature = 0.7 if temperature is None else temperature
            return session

        def save_chat_settings(
            session: WebSession,
            stream: bool,
            user_context: bool,
            user_context_rag: bool,
            web_search: bool,
            voice: bool,
            timing: bool,
            merge: bool,
        ):
            session.ui_settings = {
                "stream": stream,
                "user_context": user_context,
                "user_context_rag": user_context_rag,
                "web_search": web_search,
                "voice": voice,
                "timing": timing,
                "merge": merge,
            }
            if session.engine is not None and session.engine.state is not None and session.engine.state.started:
                session.save_ui_settings()
            return session

        def on_corpus_select(filename: str | None):
            config = load_studio_config_for_ui(root)
            return read_corpus_file(root, config, filename)

        def refresh_rag_ui(preserve_rag_checked: bool):
            state = build_rag_ui_state(root, load_corpus_preview=False)
            rag_update = (
                gr.update(value=preserve_rag_checked, interactive=state.available)
                if preserve_rag_checked is not None
                else gr.update(value=state.default_rag, interactive=state.available)
            )
            return (
                state.panel_md,
                rag_update,
                gr.update(interactive=state.available),
                gr.update(choices=state.corpus_files, value=state.corpus_file, interactive=state.available),
                gr.update(value=CORPUS_PREVIEW_PLACEHOLDER if state.corpus_files else ""),
                gr.update(interactive=state.available),
                state.status_hint,
            )

        def on_refresh_rag_clicked(current_rag: bool):
            return refresh_rag_ui(current_rag)

        def on_reindex(current_rag: bool):
            config = load_studio_config_for_ui(root)
            message = run_reindex(root, config)
            state = build_rag_ui_state(root, load_corpus_preview=False)
            return (
                message,
                state.panel_md,
                gr.update(choices=state.corpus_files, value=state.corpus_file, interactive=state.available),
                gr.update(value=CORPUS_PREVIEW_PLACEHOLDER if state.corpus_files else ""),
                gr.update(interactive=state.available),
            )

        def on_rag_search(
            query: str,
            user_context: bool,
            user_context_rag: bool,
        ):
            config = load_studio_config_for_ui(root)
            if not rag_available_in_config(config):
                return RAG_DISABLED_HINT
            return search_preview_markdown(
                root,
                config,
                query,
                user_context=user_context,
                user_context_rag=user_context_rag,
            )

        stream_cb.change(
            sync_chat_prefs,
            inputs=[session_state, stream_cb, user_context_cb, user_context_rag_cb, temp_sl],
            outputs=[session_state],
        )
        user_context_cb.change(
            sync_chat_prefs,
            inputs=[session_state, stream_cb, user_context_cb, user_context_rag_cb, temp_sl],
            outputs=[session_state],
        )
        user_context_rag_cb.change(
            sync_chat_prefs,
            inputs=[session_state, stream_cb, user_context_cb, user_context_rag_cb, temp_sl],
            outputs=[session_state],
        )
        temp_sl.change(
            sync_chat_prefs,
            inputs=[session_state, stream_cb, user_context_cb, user_context_rag_cb, temp_sl],
            outputs=[session_state],
        )
        setting_controls = [
            stream_cb, user_context_cb, user_context_rag_cb, web_search_cb, voice_cb, timing_cb, merge_cb,
        ]
        for control in setting_controls:
            control.input(
                save_chat_settings,
                inputs=[session_state, *setting_controls],
                outputs=[session_state],
                queue=False,
                show_progress="hidden",
            )
        corpus_dd.change(on_corpus_select, inputs=[corpus_dd], outputs=[corpus_tb], queue=False)
        refresh_rag_btn.click(
            on_refresh_rag_clicked,
            inputs=[user_context_rag_cb],
            outputs=[
                rag_panel_md,
                user_context_rag_cb,
                reindex_btn,
                corpus_dd,
                corpus_tb,
                rag_search_btn,
                rag_status_md,
            ],
            queue=False,
        )
        reindex_btn.click(
            on_reindex,
            inputs=[user_context_rag_cb],
            outputs=[rag_status_md, rag_panel_md, corpus_dd, corpus_tb, rag_search_btn],
            queue=False,
        )
        rag_search_btn.click(
            on_rag_search,
            inputs=[rag_query_tb, user_context_cb, user_context_rag_cb],
            outputs=[rag_search_md],
            queue=False,
        )
        rag_query_tb.submit(
            on_rag_search,
            inputs=[rag_query_tb, user_context_cb, user_context_rag_cb],
            outputs=[rag_search_md],
            queue=False,
        )

        org_dd.input(
            on_org_change,
            inputs=[org_dd, wf_dd],
            outputs=[wf_dd, talents_md, valid_wf_state, pending_wf_hint_state, wf_note_md, web_search_cb],
        )
        org_dd.change(on_observer_org_change, inputs=[org_dd], outputs=[image_observer_dd])
        upload_files.change(
            lambda files: gr.update(visible=any(
                Path(path).suffix.lower() in IMAGE_SUFFIXES for path in normalize_uploaded_files(files)
            )),
            inputs=[upload_files], outputs=[image_observer_dd], queue=False, show_progress="hidden",
        )
        wf_dd.change(
            on_wf_change,
            inputs=[org_dd, wf_dd, valid_wf_state, pending_wf_hint_state, session_state],
            outputs=[wf_dd, talents_md, valid_wf_state, pending_wf_hint_state, wf_note_md],
        )
        wf_dd.input(
            on_wf_input,
            inputs=[org_dd, wf_dd],
            outputs=[web_search_cb],
        )
        merge_cb.change(
            lambda merge: gr.update(group_consecutive_messages=merge),
            inputs=[merge_cb],
            outputs=[chatbot],
        )
        demo.load(
            on_org_change,
            inputs=[org_dd, wf_dd],
            outputs=[wf_dd, talents_md, valid_wf_state, pending_wf_hint_state, wf_note_md, web_search_cb],
        )
        demo.load(on_observer_org_change, inputs=[org_dd], outputs=[image_observer_dd])

        new_chat_btn.click(
            on_new_chat,
            inputs=[session_state, org_dd, wf_dd],
            outputs=[
                chatbot,
                session_state,
                status_tb,
                choice_row,
                msg_tb,
                upload_files,
                rag_inject_md,
                audio_player,
                playing_box,
                live_timing,
                talents_md,
            ],
        )

        submit_inputs = [
            session_state,
            msg_tb,
            org_dd,
            wf_dd,
            stream_cb,
            temp_sl,
            user_context_cb,
            user_context_rag_cb,
            upload_files,
            web_search_cb,
            voice_cb,
            timing_cb,
            merge_cb,
            image_observer_dd,
        ]
        submit_outputs = [
            chatbot,
            session_state,
            status_tb,
            choice_row,
            msg_tb,
            upload_files,
            rag_inject_md,
            talents_md,
        ]

        def add_capture(files, marker: str, request: gr.Request):
            if not local_screen_capture or not _local_capture_request_allowed(request):
                return gr.update(), "画面撮影は同一端末の localhost からのみ利用できます。"
            try:
                paths = normalize_uploaded_files(files)
                if len(paths) >= upload_limits.get("max_files", 5):
                    raise CaptureError("添付ファイル数が上限に達しています。")
                with capture_local_region(marker) as data:
                    path = save_bytes_to_cache(data, "window-capture.png", upload_files.GRADIO_CACHE)
            except CaptureCancelled as exc:
                return gr.update(), str(exc)
            except (ValueError, OSError) as exc:
                return gr.update(), f"画面を撮影できません: {exc}"
            return paths + [path], "撮影画像を添付しました。"

        capture_btn.click(
            add_capture, inputs=[upload_files, capture_marker], outputs=[upload_files, status_tb],
            js=CAPTURE_JS, queue=False, show_progress="hidden",
        ).then(None, inputs=None, outputs=None, js=CAPTURE_DONE_JS, queue=False)
        send_btn.click(on_submit, inputs=submit_inputs, outputs=submit_outputs)
        msg_tb.submit(on_submit, inputs=submit_inputs, outputs=submit_outputs)

        # 発言ごとの音声は再生開始（play）・再生完了（stop）・タイマーで順に渡す
        audio_player.play(
            audio_started_update,
            inputs=[session_state],
            outputs=[playing_box],
            queue=False,
            show_progress="hidden",
        )
        audio_player.stop(
            audio_finished_update,
            inputs=[session_state],
            outputs=[audio_player, playing_box],
            queue=False,
            show_progress="hidden",
        )
        voice_cb.change(
            reading_ui_toggle_update,
            inputs=[session_state, voice_cb],
            outputs=[engine_led, audio_player, stop_reading_btn],
            queue=False,
            show_progress="hidden",
        )
        stop_reading_btn.click(
            stop_reading_update,
            inputs=[session_state],
            outputs=[audio_player, playing_box],
            queue=False,
            show_progress="hidden",
        )
        # 音声の受け渡し・LED・ライブのチャート・表示状態を 1 本のタイマーでまとめて更新する
        voice_timer = gr.Timer(1.0)
        voice_timer.tick(
            lambda session, show, voice_on: voice_tick_update(session, show, voice_on, led_monitor.states),
            inputs=[session_state, timing_cb, voice_cb],
            outputs=[live_timing, engine_led, audio_player, stop_reading_btn, playing_box],
            queue=False,
            show_progress="hidden",
        )
        chatbot.change(None, [playing_box], None, js=SCROLL_TO_PLAYING_JS, queue=False, show_progress="hidden")
        playing_box.change(None, [playing_box], None, js=SCROLL_TO_PLAYING_JS, queue=False, show_progress="hidden")

        continue_btn.click(
            on_choice,
            inputs=[session_state, gr.State("continue")],
            outputs=[chatbot, session_state, status_tb, choice_row, msg_tb, upload_files, rag_inject_md, talents_md],
        )
        exit_btn.click(
            on_choice,
            inputs=[session_state, gr.State("exit")],
            outputs=[chatbot, session_state, status_tb, choice_row, msg_tb, upload_files, rag_inject_md, talents_md],
        )

    mount_timeline_route(demo.app, root)
    return demo


def suppress_connection_reset_log() -> None:
    # Windows の Proactor が、ブラウザ側切断時に出す無害なログだけを落とす
    class _Filter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            exc = record.exc_info[1] if record.exc_info else None
            return not isinstance(exc, ConnectionResetError)

    logging.getLogger("asyncio").addFilter(_Filter())


def main() -> None:
    parser = argparse.ArgumentParser(description="MultiRoleStudio Web UI")
    parser.add_argument("--org", default=None, help="デフォルト組織 ID")
    parser.add_argument(
        "--workflow",
        default=None,
        help="起動時に選択するワークフロー ID（省略時は組織の default_workflow、なければ直接送信）",
    )
    parser.add_argument("--root", default=".", help="プロジェクトルート")
    parser.add_argument(
        "--mapping",
        default=None,
        help="モデル割当の名前。organizations/<組織>/model_mapping.<名前>.json を使う（未指定は model_mapping.json）",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="ポート番号")
    parser.add_argument("--share", action="store_true", help="Gradio 公開トンネルを有効化")
    parser.add_argument("--no-browser", action="store_true", help="起動時にブラウザを開かない")
    parser.add_argument(
        "--host",
        default=None,
        help="待ち受けアドレス（既定: この PC のみ。別 PC から開くなら 0.0.0.0）。認証はない",
    )
    parser.add_argument(
        "--voicevox-url",
        default=None,
        help="VOICEVOX の接続先（URL または voicevox_engines.json の登録名。カンマ区切りで複数指定すると並列合成）。"
        f"未指定なら voicevox_engines.json の有効な ENGINE、無ければ環境変数 VOICEVOX_URL または {DEFAULT_BASE_URL}",
    )
    parser.add_argument("--version", action="version", version=f"MultiRoleStudioWeb {VERSION}")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    server_host = args.host or os.environ.get("GRADIO_SERVER_NAME") or "127.0.0.1"

    try:
        voicevox_url = expand_engine_spec(args.voicevox_url, root, DEFAULT_BASE_URL)
    except EngineConfigError as exc:
        parser.error(str(exc))

    print(f"[INFO] MultiRoleStudioWeb v{VERSION} 起動中 (root={root})")
    use_japanese_html_template()
    suppress_connection_reset_log()
    demo = build_ui(
        root,
        cli_org=args.org,
        cli_workflow=args.workflow,
        voicevox_url=voicevox_url,
        voicevox_url_from_config=args.voicevox_url is None,
        mapping_profile=args.mapping,
        local_screen_capture=server_host in {"127.0.0.1", "localhost", "::1"} and not args.share,
    )
    if args.host and args.host not in {"127.0.0.1", "localhost"}:
        print("[WARN] --host で外部から接続できます。認証はありません。信頼できるネットワーク内でのみ使ってください。")
    demo.launch(
        server_name=server_host,
        server_port=args.port,
        share=args.share,
        inbrowser=False,
        theme=gr.themes.Soft(),
        css=STUDIO_WEB_CSS,
        head=STUDIO_HEAD,
        prevent_thread_lock=True,
        allowed_paths=[str(root / "sessions" / "audio")],
    )
    # launch 後の app にも載せる（起動時にルートが差し替わるとライブの棒が取れない）
    mount_timeline_route(demo.app, root)
    if not args.no_browser:
        def open_browser() -> None:
            url = demo.share_url if demo.share else demo.local_url
            try:
                if not webbrowser.open(url):
                    logging.warning("ブラウザを自動起動できません。表示された URL を手動で開いてください。")
            except (OSError, webbrowser.Error) as exc:
                logging.warning("ブラウザを自動起動できません: %s", exc)

        threading.Thread(target=open_browser, daemon=True).start()
    print("[INFO] サーバー起動完了。終了するには q + Enter を押してください。")
    try:
        while True:
            if input().strip().lower() == "q":
                break
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        demo.close()
        print("[INFO] サーバーを停止しました。")


if __name__ == "__main__":
    main()
