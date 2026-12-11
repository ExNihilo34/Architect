"""The JSON shapes shared by the Architect server, the web app and the iPhone app.

Everything that crosses HTTP is a plain ``dict`` with camelCase keys. The
TypedDicts below document those dicts (and give editors type hints); they are
the contract described in docs/API.md. Keep both in sync.

Dependency rule: this module imports only the standard library, and every
other Architect module may import it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Optional, Protocol, TypedDict
from collections.abc import AsyncIterator

# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

EngineState = Literal["missing", "installing", "ready", "error"]
ServerState = Literal["stopped", "starting", "running", "restarting", "error"]
# Mirrors llama-server router model status values (plus "failed").
ModelState = Literal["unloaded", "loading", "loaded", "sleeping", "failed", "downloading"]
RemoteMode = Literal["off", "tailscale", "lan"]
# off | needs-install | needs-login | needs-https | starting | on | error
RemoteStateName = str
Fit = Literal["gpu", "partial", "cpu", "too-big", "unknown"]

BACKENDS = ("cuda", "vulkan", "cpu", "hip", "sycl")


# ---------------------------------------------------------------------------
# Status (GET /api/status, and event "status" on GET /api/events)
# ---------------------------------------------------------------------------


class AppInfo(TypedDict):
    name: str  # "Architect"
    version: str  # "1.0.1"
    os: str  # sys.platform: "win32" | "linux" | "darwin"


class EngineStatus(TypedDict, total=False):
    state: EngineState
    version: str  # llama.cpp release tag, e.g. "b12939"
    backend: str  # cuda | vulkan | cpu | hip | sycl | custom
    path: str  # full path to llama-server(.exe)
    progress: float  # 0..1 while installing
    message: str  # plain English
    updateAvailable: str  # newer tag, when one was found


class ServerStatus(TypedDict, total=False):
    state: ServerState
    message: str


class CurrentModel(TypedDict, total=False):
    id: str
    name: str
    state: ModelState
    progress: float  # 0..1 while loading
    message: str  # e.g. why loading failed
    vision: bool  # accepts images
    tools: bool  # its chat template can call tools; absent = not known yet (never loaded, or not asked)
    contextSize: int  # the real context size in tokens, once the model is loaded
    thinking: bool  # it can think before it answers; absent = not known (never loaded, or not asked)
    effort: list[str]  # the levels the picker offers besides "auto" (some of EFFORTS); [] when it can't think


class DownloadStatus(TypedDict, total=False):
    id: str  # e.g. "unsloth/gemma-4-12b-it-GGUF:Q4_K_M"
    name: str
    done: int  # bytes
    total: int  # bytes, 0 if unknown
    state: Literal["downloading", "done", "failed", "cancelled"]
    error: str


class RemoteConflict(TypedDict, total=False):
    """Something else is already shared on the PC's Tailscale address (RemoteStatus.conflict)."""

    target: str  # what is shared there now, e.g. "http://127.0.0.1:8765" ("replace" names it)
    listening: Optional[bool]  # a program answers there: True / False; None: not on this PC, or unknown
    program: str  # file name of that program ("example.exe"), "" when unknown
    summary: str  # the explanation alone, plain English (message = summary + what to do)
    address: str  # the address in question (Architect's after "replace"), https://<pc>.<tailnet>.ts.net
    canReplace: bool  # False for a share only its own program can end
    keepBothUrl: str  # Architect's address after "keep-both" (https://…ts.net:8443); "" when no port is free
    command: str  # terminal command that removes the other share; "" when there is none


class RemoteStatus(TypedDict, total=False):
    mode: RemoteMode
    state: RemoteStateName
    url: str  # best URL for other devices
    message: str  # plain-English next step
    actionUrl: str  # link the user must open to finish setup
    conflict: RemoteConflict  # only with state "error", when something else uses the Tailscale address


# What a PC's Architect can do, as listed in Status.features. Clients show Projects, the tools menu
# and the screen-control banner only when the name is listed (never by comparing versions); a
# status without "features" (Architect 1.0.x) means none.
FEATURES = ("tools", "projects", "screen", "effort", "queue", "artifacts", "memory", "threads", "appUpdate", "voice", "talk",
            "messages", "machines", "council")

# How much the model thinks before it answers (the picker in the message box): Chat.effort,
# the "effort" of send and regenerate, CurrentModel.effort. "auto" is the model's own setting
# (Settings → Models → Thinking); it is never stored (an absent Chat.effort means "auto").
EFFORTS = ("auto", "off", "low", "medium", "high")
MSG_EFFORT = "“effort” must be “auto”, “off”, “low”, “medium” or “high”."  # 400 for any other value


class ScreenStatus(TypedDict, total=False):
    """Screen control, as every device sees it (Status.screen). Readers that are not the PC
    never get typed text: see ``public`` and ``typed``."""

    enabled: bool  # the setting screenControl
    available: str  # "" or why it can't run on this PC right now (plain English)
    checked: bool  # "Check this PC" has passed
    model: str  # "" (not tested) | "pass" | "fail": the pointing test of the loaded model
    active: bool  # a run is going on: unsafe requests get 423
    chatId: str  # the chat of the run ("" when none)
    action: int  # actions carried out so far
    maxActions: int
    state: str  # "" | "running" | "waiting" | "paused"
    phase: str  # "" | "looking" | "deciding" | "asking" | "acting"
    seconds: int  # how long the current phase has lasted
    ask: str  # the question on the bar ("" when none)
    typed: int  # ask shows typed text of this many characters (see Step.typed)
    public: dict  # {"ask": "..."}: what readers that are not the PC get instead (see Step.public)


class AppUpdateStatus(TypedDict, total=False):
    """Status.appUpdate (Architect 2.1.1): Architect's own updates from its GitHub releases."""
    state: Literal["current", "checking", "available", "downloading", "ready", "installing"]
    current: str  # the running version, "2.1.1"
    latest: str  # the newer version found ("" / absent when there is none)
    skipped: bool  # the owner went back from ``latest`` (or skipped it): not installed automatically
    progress: float  # 0..1 while downloading
    canInstall: bool  # this Architect can install updates itself (the packaged Architect.exe)
    mode: Literal["auto", "ask", "off"]  # Settings → About → Updates (the setting appUpdates)
    checkedAt: str  # ISO 8601: the last time GitHub was asked
    message: str  # the last problem, in plain English
    updatedFrom: str  # the version this Architect was updated from (Settings offers to go back)
    updatedAt: str  # ISO 8601
    updateKind: Literal["update", "rollback"]


class _StatusBase(TypedDict):
    app: AppInfo
    engine: EngineStatus
    server: ServerStatus
    model: CurrentModel
    downloads: list[DownloadStatus]
    remote: RemoteStatus
    hardware: dict  # {"text": "NVIDIA GeForce RTX 4070 (12 GB) · 32 GB RAM"}
    firstRun: bool  # true until llama.cpp is installed and a model exists


class Status(_StatusBase, total=False):
    features: list[str]  # some of FEATURES; absent (Architect 1.0.x) = none
    screen: ScreenStatus  # absent = this PC has no screen control
    threads: ThreadsStatus  # what the project threads are doing (Architect 2.1)
    memory: dict  # {"version": int, "learning": bool}: version changes when Architect's memory changes
    voice: VoiceStatus  # voice typing (Architect 2.2)
    speech: SpeechStatus  # Architect's own voice, for voice conversations (Architect 2.2)
    appUpdate: AppUpdateStatus  # Architect's own updates (Architect 2.1.1)
    machines: MachinesSummary  # the machines feature (Architect 0.2): counts for the menus and badges


class MachinesSummary(TypedDict, total=False):
    """Status.machines: enough for a badge; GET /api/machines has the rest."""

    lending: bool  # Settings.lendMachine: this machine lends itself to the user's other machines
    usedBy: list[str]  # names of the machines using this one right now
    paired: int  # machines this one may use
    ready: int  # of those, the ones a model can use now
    lentBytes: int  # memory those lend (what they report)
    pairing: bool  # a pairing code is showing


# Voice typing (Architect 2.2): Settings.voiceQuality, voiceDevice and voiceLanguage.
VOICE_QUALITIES = ("auto", "fast", "balanced", "best")
VOICE_DEVICES = ("auto", "gpu", "cpu")
VOICE_LANGUAGES = ("auto", "en", "es", "fr", "de", "it", "pt", "nl", "sv", "da", "no", "fi", "pl", "cs", "el", "tr",
                   "ru", "uk", "ar", "he", "hi", "ja", "ko", "zh", "vi", "th", "id", "ms", "tl", "ro", "hu")


class VoiceStatus(TypedDict, total=False):
    """Voice typing as every device sees it (Status.voice)."""

    enabled: bool  # Settings.voice: the microphone button is shown
    state: str  # "missing" (needs its one-time download) | "installing" | "ready" | "failed" | "unavailable"
    message: str  # plain English: what is happening, or why it failed / can't be used
    progress: float  # 0..1 while installing
    downloadMB: int  # about this many MB still have to be downloaded ("missing", "failed")
    quality: str  # what Settings.voiceQuality stands for here: "fast" | "balanced" | "best"
    model: str  # its name: "Fast" | "Balanced" | "Best"
    device: str  # "gpu" | "cpu": where it runs
    language: str  # Settings.voiceLanguage
    running: bool  # the recognizer is loaded right now
    sessions: int  # dictations going on
    note: str  # e.g. it had to move to the processor


# Voice conversations (Architect 2.2): Settings.speakVoice, speakSpeed and talkMode.
SPEAK_VOICE_IDS = ("af_heart", "bf_emma", "af_nicole", "af_bella", "bf_isabella", "af_sarah", "am_michael",
                   "bm_george", "am_fenrir", "bm_daniel")  # architect.speech.SPEAK_VOICES (a test compares them)
SPEAK_SPEEDS = ("slow", "unhurried", "natural", "brisk")
TALK_MODES = ("hands-free", "push")


class SpeechStatus(TypedDict, total=False):
    """Architect's voice as every device sees it (Status.speech)."""

    enabled: bool  # Settings.talk: the voice conversation button is shown
    state: str  # "missing" (needs its one-time download) | "installing" | "ready" | "failed" | "unavailable"
    message: str  # plain English: what is happening, or why it failed / can't be used
    progress: float  # 0..1 while installing
    downloadMB: int  # about this many MB to download ("missing", "failed")
    voice: str  # Settings.speakVoice
    speed: str  # Settings.speakSpeed
    running: bool  # the voice is loaded right now
    voices: list[dict]  # [{"id", "name", "description", "accent": "us"|"gb", "gender": "f"|"m"}]
    languages: list[str]  # languages Architect can say aloud right now (others download when first heard)


# ---------------------------------------------------------------------------
# Hardware
# ---------------------------------------------------------------------------


class GPU(TypedDict, total=False):
    name: str
    vendor: Literal["nvidia", "amd", "intel", "apple", "other"]
    vramBytes: int
    freeBytes: int  # 0 if unknown
    driver: str
    cuda: str  # highest CUDA version the driver supports, e.g. "13.0"
    computeCap: str  # NVIDIA compute capability, e.g. "8.9"
    integrated: bool


class Hardware(TypedDict, total=False):
    os: str
    cpu: str
    cores: int
    threads: int
    ramBytes: int
    ramFreeBytes: int
    gpus: list[GPU]
    recommendedBackend: str  # cuda | vulkan | cpu | hip | sycl
    detectedAt: str  # ISO 8601


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class ModelSettings(TypedDict, total=False):
    """Per-model knobs. Missing keys mean "let Architect / llama.cpp decide"."""

    placement: str  # "auto" | "local" | "pool": this machine only, or across the paired machines
    contextSize: int  # 0 = Auto, -1 = model maximum, >0 = exact
    gpuLayers: str  # "" | "auto" | "all" | "<number>"
    thinking: str  # "" | "auto" | "on" | "off"
    temperature: float
    topP: float
    topK: int
    minP: float
    presencePenalty: float
    vision: bool  # use the image projector when available (default True)
    systemPrompt: str  # used for new chats with this model


class Model(TypedDict, total=False):
    id: str  # router model id (unique)
    name: str  # friendly, e.g. "Gemma 4 12B"
    quant: str
    params: str  # "12B", "35B-A3B"
    arch: str
    sizeBytes: int
    contextMax: int
    vision: bool
    source: Literal["folder", "cache"]
    path: str
    state: ModelState
    progress: float
    current: bool
    settings: ModelSettings
    fit: Fit
    fitText: str
    usable: bool  # False when Architect cannot load it (see problem)
    problem: str
    tools: bool  # can call tools, as seen the last time it was loaded; absent = never loaded
    thinking: bool  # can think before it answers, as seen the last time it was loaded; absent = not known


class CatalogEntry(TypedDict, total=False):
    id: str  # Hugging Face "user/repo:QUANT" (what llama-server -hf accepts)
    name: str
    description: str
    sizeBytes: int
    params: str
    tags: list[str]  # fast, smart, vision, small, coding, ...
    defaults: ModelSettings
    fit: Fit
    fitText: str
    installed: bool


class FoundFolder(TypedDict, total=False):
    """A folder on this PC with models Architect doesn't read yet (POST /api/models/find)."""
    path: str
    name: str
    app: str  # "LM Studio", "Jan", ...; "" for a folder of the user's own
    models: int
    sizeBytes: int
    names: list[str]  # a few of the models, for display


class ModelSearch(TypedDict, total=False):
    folders: list[FoundFolder]
    complete: bool  # False: the search ran out of time or was cancelled
    ollama: bool  # Ollama has models here (its own format: Architect can't read them)


class FolderEntry(TypedDict, total=False):
    name: str
    path: str
    models: int  # left out when there was no time to look
    kind: str  # "place" | "drive" (only in the list of places)


class FolderListing(TypedDict, total=False):
    """One folder for the folder dialog (POST /api/folders/list). Names only."""
    path: str  # "" = the list of places and drives
    name: str
    parent: Optional[str]  # "" for a drive, None for the list of places
    folders: list[FolderEntry]
    models: int
    truncated: bool
    usable: bool  # can be added as a model folder
    error: str  # plain English; "" when the folder could be read


# ---------------------------------------------------------------------------
# Chats (stored on the PC; every device sees the same history)
# ---------------------------------------------------------------------------


# Limits of what a stored message and chat may hold (architect.chats cleans to them).
MAX_STEPS = 80  # Message.steps
MAX_SOURCES = 40  # Message.sources
MAX_NOTICES = 5  # Message.notices
MAX_NOTICE_CHARS = 300
MAX_STEPS_SUMMARY = 200  # characters of Message.stepsSummary
MAX_STEP_DETAIL = 200  # characters of Step.detail
MAX_SOURCE_TITLE = 100  # characters of Source.title
MAX_SOURCE_QUOTE = 200  # characters of Source.quote


class Source(TypedDict, total=False):
    """Something a reply could cite (Message.sources). Unknown keys are kept."""

    n: int  # the number shown to the model and the user; starts at 1 in every reply
    kind: str  # "web" | "file"
    title: str  # page title or file name (at most 100 characters)
    url: str  # web only
    site: str  # web only: the host without "www."
    read: bool  # the model got its text: read_page opened it, or a file passage was handed over
    cited: bool  # set by the PC when the reply is finished: the text contains [n]
    fileId: str  # file only
    where: str  # file only: "page 3", "slide 2", "sheet Costs", a heading
    quote: str  # file only: the first 200 characters of the passage


class Step(TypedDict, total=False):
    """One use of a tool in a reply (Message.steps, and the stream event "step"). Unknown
    keys are kept.

    Screen steps: ``shot`` is for the PC only, and a step that shows typed text says so with
    ``typed``. A reader that is not the PC gets no ``shot``, and ``detail`` and ``ask`` of a
    step with ``typed`` read "Type (n characters)", or what ``public`` gives for them."""

    id: str  # "s1", "s2", ... within one message
    kind: str  # "search" | "page" | "files" | "screen" | "thread" | "thread-info" | "memory" | "checklist"
    #            (picks the icon; unknown = generic)
    tool: str  # the tool's name
    status: str  # "running" | "waiting" | "done" | "error" | "refused" | "stopped"
    title: str  # "Searching the web" / "Searched the web"
    detail: str  # the query, site, file name or screen action (at most 200 characters)
    result: str  # "5 results · DuckDuckGo"
    error: str  # a plain sentence when status is "error" or "refused"
    ms: int  # how long the tool ran
    at: int  # len(message["reasoning"]) when the step began: its place in the work row
    shot: str  # screen only, PC readers only: "<runId>/<n>" of the screenshot after the action
    ask: str  # status "waiting": the question shown on the bar
    typed: int  # screen only: detail and/or ask show typed text of this many characters
    public: dict  # screen only, optional: {"detail": "...", "ask": "..."} for readers that are not the PC


class MessageStats(TypedDict, total=False):
    promptTokens: int
    completionTokens: int
    tokensPerSecond: float
    durationMs: int
    thinkingMs: int
    steps: int  # model calls in this reply (absent or 1 = a plain reply)


# Message actions (Architect 2.2): what a thumbs down can say was wrong (Reaction.reasons).
FEEDBACK_REASONS = ("Not true", "Didn't do what I asked", "Too long", "Too short", "Should have searched the web",
                    "Hard to follow", "Other")
MAX_FEEDBACK_NOTE = 500
MAX_VERSIONS = 10  # versions kept at one place in a chat; the oldest goes first


class Reaction(TypedDict, total=False):
    """The person's thumbs up or down on a reply (Message.reaction). Architect learns from it: the
    next reply in the chat sees it, and so does Architect's memory when it updates itself."""

    value: str  # "up" | "down"
    reasons: list[str]  # down only: some of FEEDBACK_REASONS
    note: str  # what they wrote (at most MAX_FEEDBACK_NOTE characters)
    at: str  # when


class CouncilAnswer(TypedDict, total=False):
    """One council member's answer in a council reply (Message.council; architect.council)."""

    modelId: str
    modelName: str
    status: str  # "waiting" | "loading" | "thinking" | "writing" | "done" | "error" | "stopped"
    content: str  # its answer (at most architect.council.MAX_ANSWER_CHARS)
    error: str  # status "error": a plain sentence
    ms: int  # how long it took, loading included


class Message(TypedDict, total=False):
    id: str
    role: Literal["user", "assistant", "system"]
    content: str
    images: list[str]  # data: URLs (user messages)
    reasoning: str  # the model's "thinking" text
    modelId: str
    modelName: str
    createdAt: str  # ISO 8601
    stats: MessageStats
    pending: bool  # assistant reply still being written
    error: str  # set when generation failed or was stopped
    truncated: bool  # True: the reply was cut off because the model's context filled up while it was written
    via: str  # user messages: where it was sent from, "pc" or a device id (absent: Architect 1.0.x)
    steps: list[Step]  # assistant: what the tools did in this reply, in order (at most MAX_STEPS)
    sources: list[Source]  # assistant: what the reply could cite (at most MAX_SOURCES)
    notices: list[str]  # assistant: quiet lines under the reply (at most MAX_NOTICES of MAX_NOTICE_CHARS)
    stepsSummary: str  # assistant: "Thought for 9 s · Searched the web · Read a page"
    effort: str  # assistant: the thinking level it was written with ("off" ... "high"); absent = "auto"
    retryEffort: str  # assistant: the level its "used all its room for thinking" error suggests trying
    artifacts: list[ArtifactRef]  # assistant: the artifacts in this reply's text, in order (Architect 2.1)
    spoken: bool  # user messages: said aloud in a voice conversation (Architect 2.2); absent = typed
    # Message actions (Architect 2.2). In the API (never stored like this):
    versionCount: int  # this message has other versions (an edited message, a retried reply): 2 or more
    version: int  # which of them is shown, from 0 (the oldest)
    reaction: Reaction  # assistant: the person's thumbs up or down
    council: list[CouncilAnswer]  # assistant, a council reply (Architect 0.2): what each member answered first


# ---------------------------------------------------------------------------
# Artifacts (Architect 2.1): what a reply made that stands on its own, kept with its versions.
# A model writes one as a line "Artifact: <title>" and one fenced code block (architect.artifacts);
# a client that doesn't know them shows that as the titled code block it is.
# ---------------------------------------------------------------------------

ARTIFACT_KINDS = ("html", "svg", "markdown", "text", "code")


class ArtifactRef(TypedDict, total=False):
    """One entry of Message.artifacts: which version of which artifact a block of the reply is."""

    at: int  # the block's place among the artifact blocks of the reply's text (0 = the first)
    id: str
    version: int
    title: str
    kind: str  # one of ARTIFACT_KINDS
    language: str  # the fence's language, lower case ("" = none)


class ArtifactVersion(TypedDict, total=False):
    n: int  # 1, 2, 3 ... (numbers of dropped old versions are not used again)
    content: str
    createdAt: str
    messageId: str  # the reply that wrote it (absent: the person's own edit)
    modelName: str
    by: str  # "pc" or a device id, when a person saved this version


class ArtifactSummary(TypedDict, total=False):
    id: str
    chatId: str
    title: str
    kind: str
    language: str
    createdAt: str
    updatedAt: str
    version: int  # the newest version's number
    versions: int  # how many versions are kept
    chars: int  # of the newest version
    lines: int
    chatTitle: str  # in lists: the chat it was made in
    projectId: str  # in lists: that chat's project (absent = none)


class Artifact(ArtifactSummary, total=False):
    """GET /api/artifacts/{id}: the summary and, in ``history``, every kept version with its text."""

    history: list[ArtifactVersion]


# ---------------------------------------------------------------------------
# Memory (Architect 2.1): notes Architect keeps by itself and reads before it answers. One memory for
# the whole app and one per project (architect.memory). Notes belong to no model.
# ---------------------------------------------------------------------------


class MemoryNote(TypedDict, total=False):
    id: str  # its file name without ".md": [a-z0-9][a-z0-9-]{0,47}
    name: str
    description: str
    updatedAt: str
    chars: int
    facts: int  # lines
    text: str  # only when one note is read


class MemoryChange(TypedDict, total=False):
    """Something Architect learned or dropped by itself (Memory.recent, newest first)."""

    at: str
    action: str  # "remember" | "forget" | "tidy"
    scope: str  # "app" or a project id
    subject: str
    fact: str
    chatId: str
    chatTitle: str  # the chat's title when it happened ("" for a chat without one)


class Memory(TypedDict, total=False):
    """GET /api/memory and GET /api/projects/{id}/memory."""

    scope: str  # "app" or the project's id
    enabled: bool  # Settings.memory
    auto: bool  # Settings.memoryAuto
    notes: list[MemoryNote]  # without text
    recent: list[MemoryChange]
    folder: str  # only in answers to the PC itself: where the notes are on disk


# ---------------------------------------------------------------------------
# Threads (Architect 2.1): a piece of work a project runs by itself. A thread is a chat of the
# project with Chat.kind "thread"; the project's own chat (kind "project-chat") starts threads
# and gets their reports. One thread works at a time (architect.threads).
# ---------------------------------------------------------------------------

CHAT_KINDS = ("project-chat", "thread")  # Chat.kind; absent = an ordinary chat
THREAD_STATES = ("queued", "working", "waiting", "review", "done", "failed", "stopped")
THREAD_OPEN_STATES = ("queued", "working", "waiting")  # not finished yet
MAX_THREAD_TITLE = 80
MAX_THREAD_TASK = 8_000  # characters of the task a thread is given
MAX_THREAD_RESULT = 4_000
MAX_THREAD_QUESTION = 600
MAX_THREAD_OPTIONS = 4
MAX_THREAD_OPTION = 80
MAX_CHECKLIST = 12  # steps on a thread's checklist
MAX_CHECK_TEXT = 140
MAX_THREADS_OPEN = 8  # per project: queued, working or waiting at the same time


class ThreadStep(TypedDict, total=False):
    text: str
    state: str  # "todo" | "doing" | "done"


class ThreadInfo(TypedDict, total=False):
    """Chat.thread of a chat with kind "thread"."""

    state: str  # one of THREAD_STATES
    task: str  # what it was asked to do
    checklist: list[ThreadStep]
    result: str  # its own summary when it finished
    question: str  # state "waiting": what it asks the person
    options: list[str]  # ... and the answers it offers (the person may also type one)
    note: str  # why it stopped or failed, in Architect's words
    turns: int  # replies written so far
    startedBy: str  # "project-chat" (the project chat's model), "pc" or a device id
    parentId: str  # the project chat that gets the report
    createdAt: str
    startedAt: str  # when it first began to work
    finishedAt: str
    reported: bool  # its report is in the project chat


class ThreadsStatus(TypedDict, total=False):
    """Status.threads: what the runner is doing."""

    version: int  # goes up whenever any thread changed (pages then read their project again)
    working: str  # the chat id of the thread that is working now ("" = none)
    queued: int  # threads waiting for their turn
    waiting: int  # threads waiting for the person's answer
    review: int  # threads that finished or failed and were not looked at yet


class ChatTools(TypedDict, total=False):
    """The switches of one chat (Chat.tools). Only ``web`` and ``webBy`` are stored. Keys that
    begin with "screen" exist only in answers to the PC itself."""

    web: bool  # web search is on in this chat
    webBy: str  # who last changed it: "pc" or a device id
    screen: bool  # screen control is switched on for this chat (kept in memory, never stored)


class Chat(TypedDict, total=False):
    id: str
    title: str
    systemPrompt: str
    createdAt: str
    updatedAt: str
    messages: list[Message]
    generating: bool
    starred: bool
    projectId: str  # the project this chat belongs to; absent = none
    tools: ChatTools  # absent = web search off
    systemPromptBy: str  # who last changed systemPrompt: "pc" or a device id; absent = not known
    effort: str  # the chat's thinking level ("off", "low", "medium", "high"); absent = "auto"
    queue: list[QueuedMessage]  # messages waiting to be sent after the reply (oldest first); absent = none
    kind: str  # one of CHAT_KINDS; absent = an ordinary chat (Architect 2.1)
    thread: ThreadInfo  # kind "thread" only
    council: bool  # replies come from the council (Settings.councilModels, then the chosen model); absent = off


class QueuedMessage(TypedDict, total=False):
    """A message typed while a reply was being written: it is sent by itself when the reply
    finishes well, or at once with "Send now"."""

    id: str
    content: str
    images: list[str]  # data: URLs
    via: str  # where it was typed: "pc" or a device id
    createdAt: str  # ISO 8601
    effort: str  # the thinking level it goes out with ("auto" ... "high"); absent = the chat's


MAX_QUEUE = 10  # messages waiting in one chat


class ChatSummary(TypedDict, total=False):
    id: str
    title: str
    updatedAt: str
    preview: str
    generating: bool
    messages: int
    starred: bool
    projectId: str  # absent = no project
    kind: str  # one of CHAT_KINDS; absent = an ordinary chat
    thread: ThreadInfo  # kind "thread": state, checklist, question and options (without the task)


class StreamEvent(TypedDict, total=False):
    """One event of GET /api/chats/{id}/stream. type: snapshot|delta|step|done|error|idle|queue|council"""

    type: str
    messageId: str
    content: str  # delta: new text only
    reasoning: str  # delta: new thinking text only
    message: Message  # snapshot/done: the full message
    error: str
    step: Step  # step: the whole step (insert it, or replace the one with the same id)
    sources: list[Source]  # step: the sources this step added (optional)
    queue: list[QueuedMessage]  # queue (and snapshot/idle/done/error): the chat's waiting messages
    next: dict  # done: {"messageId", "assistantId"} of the queued message that was sent next
    council: list[CouncilAnswer]  # council: every member's answer so far (replaces Message.council)
    at: int  # council, with answer: which member changed (an index into Message.council)
    answer: CouncilAnswer  # council: that member's answer so far


# ---------------------------------------------------------------------------
# Projects (chats grouped under instructions and files)
# ---------------------------------------------------------------------------

MAX_PROJECTS = 200
MAX_PROJECT_NAME = 200  # characters
MAX_PROJECT_DESCRIPTION = 2_000
MAX_PROJECT_INSTRUCTIONS = 200_000
MAX_PROJECT_FILES = 50  # per project
MAX_PROJECT_FILE_BYTES = 20 * 1024 * 1024  # one file
MAX_PROJECT_FILE_NAME = 120  # characters, after cleaning


class ProjectFile(TypedDict, total=False):
    id: str  # 12 hex characters
    name: str  # the cleaned file name: what is shown and what the model is told
    kind: str  # "pdf" | "docx" | "pptx" | "xlsx" | "epub" | "html" | "text"
    sizeBytes: int
    addedAt: str  # ISO 8601
    addedBy: str  # "pc" or a device id
    status: str  # "processing" | "ready" | "empty" (no text found) | "failed"
    note: str  # plain English, e.g. why reading it failed; "" when there is nothing to say
    textChars: int  # characters of text the model can read
    pages: int  # pages, slides or sheets; 0 when the kind has none
    truncated: bool  # only the first part of a very long file is used


class Knowledge(TypedDict, total=False):
    """How a project's files reach the loaded model (Project.knowledge)."""

    mode: str  # "full" | "search" | "auto"; absent when no model is selected
    tokens: int  # what the files take
    budget: int  # what "read in full" may take with this model
    contextSize: int
    exact: bool  # False: tokens is an estimate (the model is not loaded)
    modelId: str
    modelName: str
    canSearch: bool  # the model can use the file tools


class ProjectSummary(TypedDict, total=False):
    id: str  # 16 hex characters
    name: str
    description: str  # for the person only; the model never reads it
    starred: bool
    updatedAt: str  # the newer of the project's last change and its newest chat
    files: int
    chats: int
    threads: int  # threads that are not finished (queued, working or waiting); Architect 2.1
    review: int  # threads that finished and wait to be looked at


class Project(TypedDict, total=False):
    """GET /api/projects/{id}: the summary (with ``files`` as the list), plus the rest."""

    id: str
    name: str
    description: str
    starred: bool
    createdAt: str
    updatedAt: str
    chats: int
    instructions: str
    instructionsBy: str  # who last changed the instructions: "pc" or a device id
    files: list[ProjectFile]  # newest first
    knowledge: Knowledge
    chatId: str  # the project's own chat ("" until it is first opened); Architect 2.1
    threads: list[ChatSummary]  # the project's threads, newest activity first
    artifacts: int  # artifacts made in the project's chats and threads
    memoryNotes: int  # notes in the project's memory


# ---------------------------------------------------------------------------
# Web search and screen control (answers of their routes)
# ---------------------------------------------------------------------------


class WebProvider(TypedDict, total=False):
    id: str  # "searxng" | "duckduckgo" | "mojeek" | "wikipedia"
    name: str  # "DuckDuckGo"
    state: str  # "ok" | "resting" | "unknown" | "error"
    message: str  # plain English, e.g. "DuckDuckGo: working"
    until: str  # resting: when it is tried again (ISO 8601); "" otherwise


class WebStatus(TypedDict, total=False):
    enabled: bool  # the setting webSearch
    providers: list[WebProvider]
    offline: bool  # POST /api/web/test only: nothing answered at all


class ScreenCheck(TypedDict, total=False):
    """POST /api/screen/check ("Check this PC")."""

    ok: bool
    problems: list[str]
    message: str  # the sentence to show
    scaling: int  # the display scaling in percent, e.g. 125
    at: str  # ISO 8601


class ScreenTest(TypedDict, total=False):
    """POST /api/screen/test ("Test this model")."""

    hits: int
    total: int
    coords: str  # "grid" | "pixels": how this model's answers are read
    habit: str  # "" | "pixels" | "swapped"
    secondsPerAnswer: float
    tokensPerScreenshot: int
    verdict: str  # "pass" | "fail"
    message: str


# ---------------------------------------------------------------------------
# Settings, devices, engine
# ---------------------------------------------------------------------------


# The answer (409) to a PUT /api/settings from a revision that is no longer known. Shared by
# architect.app and the gateway, which checks paired devices against the same revisions.
MSG_SETTINGS_STALE = ("These settings were changed somewhere else (another device or the tray icon) since this "
                      "page loaded them. Reload the page and try again.")

# Sentences that more than one module says.
MSG_NOT_YET = "This isn't available yet."
MSG_PROJECT_GONE = "That project doesn't exist any more."
MSG_FILE_GONE = "That file isn't in the project any more."
MSG_SCREEN_PC_ONLY = "Screen control can only be switched on at the PC itself."
MSG_SCREEN_SETTING_OFF = "Turn on screen control first: Settings → Tools."
MSG_WEB_OFF_IN_CHAT = "Web search is off in this chat."
MSG_NOT_CONFIRMED = "Not confirmed on the PC."
# HTTP 423 while screen control is running: for the PC itself, and for every other device.
MSG_LOCKED_PC = "Architect is controlling the screen right now. Stop it first (press Esc), then try again."
MSG_LOCKED_DEVICE = ("Architect is controlling the PC right now. Stop it (here, or with Esc on the PC), "
                     "then try again.")
# What Backend.confirm_native may be asked (the native question names the action).
NATIVE_CONFIRMATIONS = ("pair-code", "api-key", "remote", "requireLoginOnPC", "searxngUrl")
SCREEN_KEEP_DAYS = (0, 1, 7)  # Settings.screenKeepDays


class Settings(TypedDict, total=False):
    lendMachine: bool  # this machine lends its memory to the user's paired machines (architect.cluster)
    machineName: str  # how the other machines name this one ("" = the computer's own name)
    lendMemory: bool  # with an NVIDIA card: lend the computer's memory (RAM) as well (rpc-server --device CUDA0,CPU)
    councilModels: list[str]  # the council (architect.council): up to 4 model ids that answer before the chosen model
    userName: str  # used in the greeting ("Good evening, Alex")
    startAtLogin: bool
    openChatOnStartup: bool
    openAs: Literal["app", "browser"]  # app = chromeless Edge window
    autoLoadLastModel: bool
    modelFolders: list[str]
    remoteMode: RemoteMode
    keepAwake: bool  # keep the PC from going to sleep by itself while remote access is on (default True)
    requireLoginOnPC: bool  # False: the PC's own browser is trusted without pairing
    idleUnloadMinutes: int  # free GPU memory after idle minutes (0 = never)
    engineBackend: str  # auto | cuda | vulkan | cpu | hip | sycl | custom
    enginePath: str  # used when engineBackend == "custom"
    checkUpdates: bool  # look for a newer llama.cpp once a day
    engineAutoUpdate: bool  # install a newer llama.cpp by itself (weekly at most, when quiet; default True; PC only)
    appUpdates: Literal["auto", "ask", "off"]  # Architect's own updates (default "auto"; only the PC may change it)
    digitalRain: bool  # the falling-glyph background animation is on (main pane, sign-in, setup)
    rainStrength: str  # "quiet" | "full": how strong the animation is
    sendWithEnter: bool  # Enter sends, Shift+Enter = new line (default True)
    artifacts: bool  # models are told how to make artifacts, and replies' artifacts are kept (default True)
    memory: bool  # Architect's memory is read before every reply (default True)
    memoryAuto: bool  # Architect updates its memory by itself after replies (default True)
    # Voice typing (Architect 2.2)
    voice: bool  # the microphone button is shown (default True)
    voiceQuality: str  # one of VOICE_QUALITIES (default "auto")
    voiceLanguage: str  # one of VOICE_LANGUAGES (default "auto": detected)
    voiceDevice: str  # one of VOICE_DEVICES (default "auto"); only the PC can change it
    # Voice conversations (Architect 2.2)
    talk: bool  # the voice conversation button is shown (default True)
    speakVoice: str  # one of SPEAK_VOICE_IDS (default "af_heart": warm and calm)
    speakSpeed: str  # one of SPEAK_SPEEDS (default "unhurried")
    talkMode: str  # one of TALK_MODES (default "hands-free": a pause ends your turn; "push": hold to talk)
    talkInterrupt: bool  # talking while Architect speaks stops it (default True)
    # Tools (all of them can only be changed on the PC itself)
    webSearch: bool  # web search can be switched on in chats (default True); off: no chat searches
    webSearchDefault: bool  # new chats start with web search switched on (default False)
    searxngUrl: str  # the owner's own SearXNG, searched first ("" = none); http(s), at most 300 characters
    screenControl: bool  # screen control can be switched on in chats (default False)
    screenConfirm: Literal["each"]  # when screen control asks: before every action (the only mode)
    screenMaxActions: int  # a screen run stops after this many actions (5 to 30, default 15)
    screenMaxMinutes: int  # ... and after this many minutes (2 to 30, default 10)
    screenKeepDays: int  # how long screenshots of screen runs are kept: 0 (until the run ends), 1 or 7
    # Changes whenever the settings change (on any device, the tray icon or Architect itself).
    # GET returns it; a PUT of the whole object sends back the revision it loaded, and then
    # only the fields that page changed are applied (an unknown revision gets 409).
    revision: int


class Device(TypedDict, total=False):
    id: str
    name: str
    kind: Literal["browser", "app", "api"]
    createdAt: str
    lastSeen: str
    lastIp: str
    current: bool


class PairCode(TypedDict, total=False):
    code: str  # "ABCD-EFGH"
    expiresAt: str
    url: str  # opens the web app on another device and pairs it
    qr: str  # data:image/png;base64 QR code of url (or of the code)
    serverUrl: str  # what to type into the native iPhone app


class EngineInfo(TypedDict, total=False):
    status: EngineStatus
    latest: str
    backends: list[str]  # backends offered for this PC, best first
    installed: list[str]  # e.g. ["b12939-cuda"]
    devices: list[str]  # llama-server --list-devices lines
    vcRuntimeOk: bool  # Windows: Microsoft Visual C++ runtime present
    classicUrl: str  # llama.cpp's own chat page on this PC ("http://127.0.0.1:8687/"); "" when it isn't being served


# ---------------------------------------------------------------------------
# What the HTTP gateway needs from the rest of the app. architect.app.App
# implements it; tests use fakes. Errors that should reach the user are raised
# as UserError (message is shown as-is).
# ---------------------------------------------------------------------------


class UserError(Exception):
    """An error whose message is safe and helpful to show to the user."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


class NotFound(UserError):
    def __init__(self, message: str = "Not found."):
        super().__init__(message, 404)


class Busy(UserError):
    def __init__(self, message: str = "Architect is still writing a reply in this chat."):
        super().__init__(message, 409)


class NotYet(UserError):
    """A part of Architect that isn't built in yet was asked for (501)."""

    def __init__(self, message: str = MSG_NOT_YET):
        super().__init__(message, 501)


class Backend(Protocol):
    def status(self) -> Status: ...
    def subscribe(self) -> Subscription: ...

    async def hardware(self) -> Hardware: ...

    async def models(self) -> list[Model]: ...
    async def select_model(self, model_id: str) -> None: ...
    async def unload_model(self) -> None: ...
    async def set_model_settings(self, model_id: str, settings: ModelSettings) -> Model: ...
    async def rescan_models(self) -> None: ...
    async def find_models(self) -> ModelSearch:
        """Look on this PC for folders with models Architect doesn't read yet. Bounded in time; one
        search at a time (a second caller waits for the same result). PC-only in the gateway."""
    async def cancel_find_models(self) -> None: ...
    async def list_folder(self, path: str) -> FolderListing:
        """The sub-folders of ``path`` ("" = places and drives), names only. PC-only in the gateway."""
    async def catalog(self) -> list[CatalogEntry]: ...
    async def download_model(self, model_id: str) -> None: ...
    async def cancel_download(self, model_id: str) -> None: ...
    async def delete_model(self, model_id: str) -> None: ...

    # Chats. ``from_pc``: the request came from the PC itself (AuthResult.from_pc). ``by`` and
    # ``via``: who asked, "pc" or a device id. ``tools``: {"web": bool, "screen": bool}, only the
    # keys given change (None: leave as it is; on create: web search as Settings says). The
    # gateway has already refused ``tools["screen"] = True`` from anything but the PC.
    async def chats(self) -> list[ChatSummary]: ...
    async def create_chat(self, title: str = "", system_prompt: str = "", *, project_id: str = "",
                          tools: Optional[dict] = None, from_pc: bool = False, by: str = "",
                          council: bool = False) -> Chat: ...
    async def get_chat(self, chat_id: str) -> Chat: ...
    async def update_chat(self, chat_id: str, title: Optional[str] = None,
                          system_prompt: Optional[str] = None,
                          starred: Optional[bool] = None, *, project_id: Optional[str] = None,
                          tools: Optional[dict] = None, from_pc: bool = False, by: str = "",
                          effort: Optional[str] = None, council: Optional[bool] = None) -> Chat:
        """``project_id``: None = leave as it is, "" = no project. ``effort``: None = leave as it
        is, else one of EFFORTS ("auto" removes the chat's level). ``council``: None = leave as it
        is, else the chat's council switch (Architect 0.2)."""
    async def delete_chat(self, chat_id: str) -> None: ...
    async def send_message(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                           from_pc: bool = False, via: str = "", force: str = "",
                           effort: Optional[str] = None, spoken: bool = False) -> tuple[Message, str]:
        """``force``: "" or "web_search" (the reply's first step must be a search; 409 with a
        plain sentence when that isn't possible in this chat). ``effort``: None = the chat's own
        level, else one of EFFORTS, which also becomes the chat's level. ``spoken``: the message
        was said in a voice conversation (the reply is written to be heard)."""
    async def regenerate(self, chat_id: str, *, from_pc: bool = False, force: str = "",
                         effort: Optional[str] = None, message_id: str = "") -> str:
        """Write a reply again: the last one, or ``message_id`` (any reply: the chat branches
        there). What was there before is kept as another version."""
    # Message actions (Architect 2.2)
    async def edit_message(self, chat_id: str, message_id: str, content: str, *, from_pc: bool = False,
                           via: str = "", force: str = "", effort: Optional[str] = None) -> tuple[Message, str]:
        """Change one of the person's messages and answer it again (the old one, and all that
        followed it, stays as another version). Returns what send_message returns."""
    async def delete_message(self, chat_id: str, message_id: str) -> Chat:
        """Delete a message (the person's goes with Architect's reply to it); where it has other
        versions, only the one shown. Returns the chat."""
    async def show_version(self, chat_id: str, message_id: str, version: int) -> Chat: ...
    async def react(self, chat_id: str, message_id: str, reaction: Optional[dict]) -> Message:
        """A thumbs up or down on a reply (Reaction), or None to take it back. Returns the reply."""
    async def stop_generation(self, chat_id: str) -> None: ...
    def stream_chat(self, chat_id: str) -> AsyncIterator[StreamEvent]: ...

    # The queue: messages typed while a reply is being written (see ChatManager.queue_add).
    async def queue_message(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                            from_pc: bool = False, via: str = "", effort: Optional[str] = None
                            ) -> tuple[list[QueuedMessage], Optional[tuple[Message, str]]]:
        """Line up a message: ``(queue, None)``, or ``(queue, (message, assistantId))`` when it
        was sent at once because no reply was being written and nothing else waited."""
    async def edit_queued(self, chat_id: str, item_id: str, content: str, *, from_pc: bool = False,
                          by: str = "") -> list[QueuedMessage]: ...
    async def remove_queued(self, chat_id: str, item_id: str) -> list[QueuedMessage]: ...
    async def send_queued_now(self, chat_id: str, item_id: str, *, from_pc: bool = False,
                              by: str = "") -> tuple[Message, str]:
        """Stop the reply being written (keeping its text) and send this waiting message now."""

    # Projects. Ids were checked by the gateway ([a-f0-9]{8,32}); a project or file that is gone
    # raises NotFound(MSG_PROJECT_GONE) / NotFound(MSG_FILE_GONE).
    async def projects(self) -> list[ProjectSummary]: ...
    async def create_project(self, name: str, description: str = "", instructions: str = "", *,
                             by: str = "pc") -> Project: ...
    async def get_project(self, project_id: str) -> Project: ...
    async def update_project(self, project_id: str, *, name: Optional[str] = None,
                             description: Optional[str] = None, instructions: Optional[str] = None,
                             starred: Optional[bool] = None, by: str = "pc") -> Project: ...
    async def delete_project(self, project_id: str, *, delete_chats: bool = False, by: str = "pc") -> None: ...
    def check_project_upload(self, project_id: str, size: int) -> None:
        """Called before an upload's body is read; ``size`` is the most the file can be, in
        bytes. Raises UserError when the project can't take it (404 gone, 409 full or too many
        files waiting, 507 no room). Must not block."""
    async def add_project_file(self, project_id: str, name: str, data: bytes, *, added_by: str) -> ProjectFile: ...
    async def delete_project_file(self, project_id: str, file_id: str, *, by: str = "pc") -> None: ...
    async def project_file_text(self, project_id: str, file_id: str, offset: int = 0,
                                limit: int = 20_000) -> dict:
        """{"text": str, "offset": int, "total": int}: the text the model reads, in pieces."""
    def project_file_path(self, project_id: str, file_id: str) -> tuple[Path, str]:
        """(path of the original file, its name for a download)."""

    # Artifacts (Architect 2.1). An artifact or version that is gone raises NotFound.
    async def artifacts(self, *, chat_id: str = "", project_id: str = "") -> list[ArtifactSummary]:
        """Newest change first: of one chat, of one project's chats, or all of them."""
    async def get_artifact(self, artifact_id: str) -> Artifact: ...
    async def artifact_version(self, artifact_id: str, n: Optional[int] = None) -> tuple[ArtifactSummary, ArtifactVersion]:
        """(summary, one version with its text); ``n`` None: the newest."""
    async def save_artifact(self, artifact_id: str, content: str, *, by: str = "pc") -> Artifact:
        """The person's own edit becomes the newest version."""
    async def rename_artifact(self, artifact_id: str, title: str) -> Artifact: ...
    async def delete_artifact(self, artifact_id: str) -> None: ...

    # Memory (Architect 2.1). ``scope`` is "app" or a project id; a note that is gone raises NotFound.
    async def memory(self, scope: str = "app", *, from_pc: bool = False) -> Memory: ...
    async def memory_note(self, scope: str, note: str) -> MemoryNote: ...
    async def save_memory_note(self, scope: str, note: Optional[str], *, name: Optional[str] = None,
                               text: Optional[str] = None) -> MemoryNote:
        """Create a note (``note`` None) or change one."""
    async def delete_memory_note(self, scope: str, note: str) -> None: ...
    async def clear_memory(self, scope: str) -> None: ...
    async def export_memory(self, scope: str) -> str:
        """The whole memory as one Markdown text."""

    # Threads (Architect 2.1): chats of a project that work by themselves.
    async def project_chat(self, project_id: str, *, by: str = "pc") -> Chat:
        """The project's own chat, made when there is none yet."""
    async def start_thread(self, project_id: str, title: str, task: str, *, by: str = "pc") -> Chat: ...
    async def thread_action(self, chat_id: str, action: str, *, answer: str = "", by: str = "pc") -> Chat:
        """``action``: "stop", "resume", "done" (looked at: file it) or "answer" (with ``answer``)."""

    # Web search
    async def web_status(self) -> WebStatus: ...
    async def web_test(self) -> WebStatus:
        """One live query per search service. PC-only in the gateway."""

    # Screen control and the test report (all but stop_screen are PC-only in the gateway)
    async def stop_screen(self) -> None:
        """Stop a running screen run. Nothing happens when none is running."""
    async def screen_check(self) -> ScreenCheck: ...
    async def screen_test(self) -> ScreenTest: ...
    def screenshot_path(self, chat_id: str, run_id: str, n: int) -> Path:
        """The screenshot after step ``n`` of that run: <screens>/<chat_id>/<run_id>/NNN.jpg.
        Raises NotFound when there is none."""
    async def delete_screenshots(self) -> None: ...
    async def diagnose(self) -> dict:
        """Run the checks and save the test report: {"path": str, "message": str}."""
    def locked_reason(self, *, from_pc: bool) -> str:
        """Empty normally. While a screen run is active: the sentence for HTTP 423 (MSG_LOCKED_PC
        for the PC itself, MSG_LOCKED_DEVICE for everyone else). Called for every unsafe request,
        so it must be quick."""
    async def confirm_native(self, what: str) -> bool:
        """Ask the person at the PC with a native Yes/No question before a guarded action
        (``what`` is one of NATIVE_CONFIRMATIONS). True at once while the setting screenControl
        is off. False: No, no answer in 60 seconds, or another question is already open."""

    def settings(self) -> Settings: ...
    async def update_settings(self, settings: Settings) -> Settings: ...

    async def engine(self) -> EngineInfo: ...

    # Voice typing (Architect 2.2). ``owner`` is the device id ("pc" for the PC itself): a dictation
    # can only be used by the device that started it.
    async def install_voice(self) -> None: ...
    async def cancel_voice_install(self) -> None: ...
    async def remove_voice(self) -> None: ...
    async def dictation_open(self, owner: str) -> dict: ...
    async def dictation_audio(self, dictation_id: str, owner: str, seq: int, pcm: bytes, *,
                              final: bool = False) -> dict: ...
    async def dictation_cancel(self, dictation_id: str, owner: str) -> None: ...
    # Voice conversations (Architect 2.2): Architect's voice.
    async def install_speech(self, language: str = "") -> None: ...
    async def cancel_speech_install(self) -> None: ...
    async def speak(self, text: str, *, voice: str = "", language: str = "", speed: str = "") -> bytes:
        """A WAV file of ``text`` read aloud (UserError 409 when the voice isn't ready or is off)."""
    async def warm_speech(self) -> None: ...
    async def remove_speech(self) -> None: ...
    async def install_engine(self, backend: str = "auto") -> None: ...
    async def restart_server(self) -> None: ...

    # Architect's own updates (Architect 2.1.1): GET /api/app-update and its POSTs
    def app_update(self) -> dict[str, Any]: ...
    async def check_app_update(self) -> dict[str, Any]: ...
    async def install_app_update(self) -> None: ...
    async def rollback_app_update(self) -> str: ...
    def skip_app_update(self, version: str) -> dict[str, Any]: ...

    async def remote_status(self) -> RemoteStatus: ...
    async def set_remote_mode(self, mode: RemoteMode) -> RemoteStatus: ...
    async def resolve_remote(self, how: str, target: str = "") -> RemoteStatus:
        """Settle a RemoteStatus.conflict as the person at the PC chose: ``"replace"`` (remove the
        share named by ``target`` and put Architect there) or ``"keep-both"`` (Architect gets its own port)."""
    async def remote_urls(self) -> list[str]: ...

    # Machines (architect.cluster): the user's other computers that lend this one their memory.
    def machines(self, *, from_pc: bool) -> dict[str, Any]:
        """Everything Settings → Machines shows; the pairing code only for the PC itself."""
    async def search_machines(self, *, from_pc: bool) -> dict[str, Any]: ...
    async def add_machine(self, address: str, code: str) -> dict[str, Any]: ...
    async def remove_machine(self, machine_id: str) -> dict[str, Any]: ...
    async def set_machine_enabled(self, machine_id: str, enabled: bool) -> dict[str, Any]: ...
    async def open_machine_pairing(self) -> dict[str, Any]: ...
    async def close_machine_pairing(self) -> dict[str, Any]: ...
    async def forget_machine_user(self, machine_id: str) -> dict[str, Any]: ...
    async def clear_machine_cache(self) -> dict[str, Any]: ...

    def logs(self, source: str, tail: int) -> str: ...

    def upstream(self) -> Optional[tuple[str, str]]:
        """(base_url, api_key) of the running llama-server router, or None (also while it starts,
        restarts or stops, when the key must not be sent to its port)."""

    def resolve_model_for_api(self, requested: str) -> str:
        """Map an OpenAI request's "model" to a router model id (unknown -> current)."""

    def quit(self) -> None: ...


class Subscription(Protocol):
    """Returned by Backend.subscribe(): async-iterate to get fresh Status dicts."""

    def __aiter__(self) -> AsyncIterator[Status]: ...
    def close(self) -> None: ...


JSON = dict[str, Any]
