import {
  Canvas,
  Clipboard,
  Easing,
  Path2D,
  Scroll,
  Text,
  View,
  batch,
  cleanup,
  computed,
  createAnimatedValue,
  host,
  mount,
  reduceMotion,
  signal,
  untracked,
  type JSX,
  type ScrollRef,
} from "nsh";
import { Button as Press, Collapsible, Dialog, Popover, TextView } from "nsh/base";
import { Button, Card, Empty, Input, theme, token } from "morph/ui";

type RunKind = "build" | "review" | "ship";
type StageKey = "backlog" | "new" | "review" | "ready" | "done";

interface UsageInfo {
  total_tokens?: number;
  cost_usd?: number;
}

interface ActiveRun {
  run: RunKind;
  items: string[];
  since?: number;
  session?: string;
  coder?: string;
  waiting_kind?: string;
  ask_summary?: string;
  usage?: UsageInfo | null;
}

interface LiveRun {
  run: RunKind;
  items: string[];
  session: string;
  mode: "running" | "waiting";
  waiting_kind: string;
  ask_summary: string;
  usage: UsageInfo | null;
  coder: string;
}

interface ItemSection {
  who: string;
  kind: string;
  time: string;
  body: string;
}

interface BoardItem {
  id: string;
  label: string;
  slug: string;
  folder: StageKey;
  file: string;
  title: string;
  branch: string;
  link: string;
  round: number;
  turn: string;
  ask: string;
  since: number;
  age: string;
  when: string;
  changed: number;
  changed_date: string;
  changed_month: string;
  changed_when: string;
  problems: string[];
  steps: [string, string, string][];
  sections: ItemSection[];
  trimmed?: boolean;
}

interface RepoBoard {
  repo: string;
  name: string;
  rev?: string;
  prefix?: string;
  github_url?: string;
  owners?: string[];
  has_local?: boolean;
  tracked?: boolean;
  running?: string[];
  active?: ActiveRun[];
  counts?: [number, number, number];
  sum?: string;
  sum_tip?: string;
  yours?: number;
  sent_back?: number;
  avg?: Record<string, string>;
  drawn?: string;
  drawn_full?: string;
  note?: string;
  problem?: string;
  left_out?: number;
  items?: BoardItem[];
}

interface FactoryState {
  version?: number;
  at?: number;
  root?: string;
  coders?: Partial<Record<RunKind, string>>;
  last_launched?: {
    action?: string;
    repo?: string;
    items?: string[];
    session?: string;
    coder?: string;
    at?: number;
  };
  repos?: RepoBoard[];
}

interface CoderOverride {
  value: string;
  base: string;
}

interface InFlightAction {
  action: string;
  repo: string;
  args: Record<string, unknown>;
  timer: number;
}

interface StartedRun {
  at: number;
  wall: number;
  session: string;
  items: string[];
  coder: string;
}

const REPO_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]*\/[A-Za-z0-9][A-Za-z0-9_.-]*$/;
const NUMBERED_ID_RE = /^(?:[A-Z]+\d+|\d{4})$/;
const MOVE_TOKEN_RE = /^(?:[A-Z]+\d+|\d{4}|[a-z0-9]+(?:-[a-z0-9]+)*)$/;
const DONE_SHOWN = 4;
const STALE_SEC = 120;
const REFRESH_EVERY_MS = 180_000;
const STATUS_EVERY_MS = 6_000;
const TOC_MIN_SECTIONS = 3;

const STAGES: { key: StageKey; title: string; role: "parked" | "work" | "gate" | "side" }[] = [
  { key: "backlog", title: "Backlog", role: "parked" },
  { key: "new", title: "New", role: "work" },
  { key: "review", title: "Review", role: "work" },
  { key: "ready", title: "Ready", role: "gate" },
  { key: "done", title: "Done", role: "side" },
];

const RUN_LABEL: Record<string, string> = {
  build: "Build",
  review: "Review",
  ship: "Ship",
  clean: "Clean",
};

const RUN_ING: Record<RunKind, string> = {
  build: "Building",
  review: "Reviewing",
  ship: "Shipping",
};

const CODER_PRESETS = [
  { value: "codex", label: "Codex", short: "Codex" },
  { value: "claude", label: "Claude Code", short: "Claude" },
  { value: "agy", label: "Antigravity", short: "Antigravity" },
  { value: "grok", label: "Grok Build", short: "Grok" },
  { value: "copilot", label: "Copilot", short: "Copilot" },
  { value: "muse", label: "Muse Code", short: "Muse" },
];

const CODER_ALIASES: Record<string, string> = {
  codex: "codex",
  claude: "claude",
  "claude code": "claude",
  cc: "claude",
  agy: "agy",
  antigravity: "agy",
  grok: "grok",
  "grok build": "grok",
  copilot: "copilot",
  "github copilot": "copilot",
  muse: "muse",
  "muse code": "muse",
};

const UNSPECIFIED_CODERS = new Set(["", "default", "auto", "unspecified", "none"]);

function isBgAction(name: string): boolean {
  return name === "refresh" || name === "status" || name === "track";
}

function normalizeCoder(raw: unknown): string {
  const clean = String(raw ?? "")
    .replace(/[\x00-\x1f\x7f]+/g, " ")
    .trim();
  if (!clean || clean.length > 120 || UNSPECIFIED_CODERS.has(clean.toLowerCase())) return "";
  return CODER_ALIASES[clean.toLowerCase()] ?? clean;
}

function parseHexRGB(raw: unknown, fallback: [number, number, number]): [number, number, number] {
  const s = String(raw ?? "").trim();
  const m6 = /^#([0-9a-f]{6})([0-9a-f]{2})?$/i.exec(s);
  if (m6) {
    const n = parseInt(m6[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }
  const m3 = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(s);
  if (m3) {
    return [parseInt(m3[1] + m3[1], 16), parseInt(m3[2] + m3[2], 16), parseInt(m3[3] + m3[3], 16)];
  }
  const mr = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i.exec(s);
  if (mr) return [Number(mr[1]), Number(mr[2]), Number(mr[3])];
  return fallback;
}

function beamSliceColor(body: [number, number, number], head: [number, number, number], t: number): string {
  if (t <= 0.72) {
    const a = (t / 0.72).toFixed(3);
    return `rgba(${body[0]},${body[1]},${body[2]},${a})`;
  }
  const k = (t - 0.72) / 0.28;
  const r = Math.round(body[0] + (head[0] - body[0]) * k);
  const g = Math.round(body[1] + (head[1] - body[1]) * k);
  const b = Math.round(body[2] + (head[2] - body[2]) * k);
  return `rgb(${r},${g},${b})`;
}

/** Native GPU BorderBeam matching Mister Morph Console's BorderBeam.tsx (2.3s/lap, 14 gradient slices). */
function NativeBorderBeam(props: { tone?: "blue" | "amber"; pill?: boolean; length?: number; testID?: string }) {
  const LAP_MS = 2300;
  const SLICES = 14;
  const REST = 0.12;
  const phase = createAnimatedValue(REST);
  const still = untracked(reduceMotion);
  if (!still) {
    phase.set(0);
    void phase.keyframes([0, 1], { duration: LAP_MS, easing: Easing.linear, iterations: "infinite" });
  }
  cleanup(() => void phase.stop());

  return (
    <Canvas
      accessibilityElementsHidden
      testID={props.testID}
      class="absolute"
      style={{ left: -1, top: -1, right: -1, bottom: -1, pointerEvents: "none" }}
      draw={(cx, size) => {
        // Track theme() reactively so switching Console themes repaints the beam immediately.
        const currentTheme = theme();
        const dark = currentTheme?.scheme === "dark";
        const w = size.width - 1;
        const h = size.height - 1;
        if (w <= 2 || h <= 2) return;

        const body =
          props.tone === "amber"
            ? parseHexRGB(token("warn-dark"), dark ? [240, 198, 116] : [138, 79, 12])
            : parseHexRGB(token("blue"), dark ? [207, 163, 90] : [63, 103, 147]);
        const head: [number, number, number] =
          props.tone === "amber"
            ? [239, 200, 140]
            : parseHexRGB(token("blue-lighter"), dark ? [125, 100, 56] : [164, 187, 214]);

        const rawCtlRadius = parseFloat(String(token("radius-control") ?? "8")) || 8;
        const wantedRadius = props.pill ? 999 : rawCtlRadius;
        const r = Math.min(wantedRadius, w / 2, h / 2);
        const perimeter = Math.max(8, 2 * (w + h) - 8 * r + 2 * Math.PI * r);
        const length = Math.min(props.length ?? 110, perimeter * 0.45);
        const slice = length / SLICES;

        const border = new Path2D();
        border.roundRect(0.5, 0.5, w, h, r);
        const dash: [number, number] = [slice + 0.18, Math.max(1, perimeter - slice - 0.18)];
        const colors = Array.from({ length: SLICES }, (_, k) => beamSliceColor(body, head, (k + 0.5) / SLICES));
        const offsets = Array.from({ length: SLICES }, (_, k) => {
          const at = k * slice;
          return phase.interpolate({ inputRange: [0, 1], outputRange: [-at, -at - perimeter] });
        });

        const pass = (lineWidth: number, alpha: number) => {
          cx.lineWidth = lineWidth;
          cx.globalAlpha = alpha;
          cx.lineCap = "butt";
          cx.setLineDash(dash);
          for (let k = 0; k < SLICES; k++) {
            cx.strokeStyle = colors[k];
            cx.lineDashOffset = offsets[k];
            cx.stroke(border);
          }
        };

        pass(4.2, 0.1);
        pass(2.3, 0.2);
        pass(1.1, 1);
      }}
    />
  );
}

function countsOf(repo: RepoBoard | null): [number, number, number] {
  if (!repo) return [0, 0, 0];
  if (Array.isArray(repo.counts) && repo.counts.length === 3) {
    return [Number(repo.counts[0]) || 0, Number(repo.counts[1]) || 0, Number(repo.counts[2]) || 0];
  }
  const raw = String(repo.sum ?? "").replace(/<[^>]+>/g, "");
  const g = /(\d+)\s+at your gates/.exec(raw);
  const w = /(\d+)\s+with the agent/.exec(raw);
  const d = /(\d+)\s+done/.exec(raw);
  return [g ? Number(g[1]) : Number(repo.yours) || 0, w ? Number(w[1]) : 0, d ? Number(d[1]) : 0];
}

function formatSpend(usage: UsageInfo | null | undefined): string {
  if (!usage || typeof usage !== "object") return "";
  const cost = Number(usage.cost_usd) || 0;
  if (cost >= 0.005) return `$${cost.toFixed(2)}`;
  if (cost > 0) return `$${cost.toFixed(4)}`;
  const tok = Number(usage.total_tokens) || 0;
  if (tok >= 1000) return `${(tok / 1000).toFixed(1).replace(/\.0$/, "")}k tok`;
  if (tok > 0) return `${tok} tok`;
  return "";
}

function sectionGist(body: string): string {
  for (const line of body.split(/\r?\n/)) {
    const cleaned = line
      .replace(/^\s*(?:#+|[-*]|\d+\.)\s+/, "")
      .replace(/[`*]/g, "")
      .trim();
    if (cleaned) return cleaned.slice(0, 72);
  }
  return "";
}

interface ParsedReviewBody {
  verdict: string;
  head: string;
  fix: { sev: string; text: string }[];
  notes: { sev: string; text: string }[];
  restMarkdown: string;
}

function parseReviewSection(body: string): ParsedReviewBody {
  let verdict = "";
  let head = "";
  const fix: { sev: string; text: string }[] = [];
  const notes: { sev: string; text: string }[] = [];
  const rest: string[] = [];
  let listMode: "" | "fix" | "notes" = "";
  let inFence = false;

  for (const line of body.split(/\r?\n/)) {
    if (line.trimStart().startsWith("```")) {
      inFence = !inFence;
      listMode = "";
      rest.push(line);
      continue;
    }
    if (inFence) {
      rest.push(line);
      continue;
    }
    const mv = /^verdict:\s*(\w+)\s*$/i.exec(line);
    if (mv && !verdict) {
      verdict = mv[1].toLowerCase();
      listMode = "";
      continue;
    }
    const mh = /^head:\s*([0-9a-f]{7})[0-9a-f]*\s*$/i.exec(line);
    if (mh && !head) {
      head = mh[1];
      listMode = "";
      continue;
    }
    const ml = /^(fix|notes):\s*$/i.exec(line);
    if (ml) {
      listMode = ml[1].toLowerCase() === "fix" ? "fix" : "notes";
      continue;
    }
    if (listMode) {
      const itemMatch = /^\s*(?:[-*]|\d+\.)\s+(.*)$/.exec(line);
      if (itemMatch) {
        const sevMatch = /^\[(P\d)\]\s+(.*)$/.exec(itemMatch[1]);
        const entry = sevMatch ? { sev: sevMatch[1], text: sevMatch[2] } : { sev: "", text: itemMatch[1] };
        (listMode === "fix" ? fix : notes).push(entry);
        continue;
      }
      if (!line.trim()) continue;
      listMode = "";
    }
    rest.push(line);
  }
  return { verdict, head, fix, notes, restMarkdown: rest.join("\n").trim() };
}

function SummaryCapsule(props: { counts: [number, number, number]; tip?: string; testID?: string }) {
  return (
    <View
      accessibilityLabel={props.tip ?? `${props.counts[0]} at your gates, ${props.counts[1]} with the agent, ${props.counts[2]} done`}
      testID={props.testID}
      class="flex-row items-center gap-1 rounded-full border border-line-faint bg-muted px-2 py-0.5 min-h-[22px]"
    >
      <Text class={`font-mono text-(--text-11) ${props.counts[0] ? "font-semibold text-warn" : "text-placeholder"}`}>
        {String(props.counts[0])}
      </Text>
      <Text class="font-mono text-(--text-11) text-line">/</Text>
      <Text class={`font-mono text-(--text-11) ${props.counts[1] ? "font-semibold text-blue" : "text-placeholder"}`}>
        {String(props.counts[1])}
      </Text>
      <Text class="font-mono text-(--text-11) text-line">/</Text>
      <Text class={`font-mono text-(--text-11) ${props.counts[2] ? "text-ok" : "text-placeholder"}`}>
        {String(props.counts[2])}
      </Text>
    </View>
  );
}

function StageNode(props: { role: "parked" | "work" | "gate" | "side"; isGate: boolean; isLive: boolean; isEmpty: boolean }) {
  return (
    <If
      when={props.isGate}
      else={
        <View
          class={`size-2.5 rounded-full border ${
            props.isLive
              ? "border-blue bg-selection"
              : props.role === "parked"
                ? "border-dashed border-placeholder bg-card"
                : props.isEmpty
                  ? "border-line bg-card"
                  : "border-muted-foreground bg-card"
          }`}
        />
      }
    >
      <View class="size-2.5 rounded-[2px] bg-warn" style={{ transform: [{ rotate: "45deg" }] }} />
    </If>
  );
}

function CountBadge(props: { count: number; isGate: boolean; isEmpty: boolean }) {
  return (
    <View
      class={`min-w-5 min-h-5 px-1.5 rounded-full items-center justify-center ${
        props.isEmpty ? "bg-transparent" : props.isGate ? "bg-warn-soft" : "bg-muted"
      }`}
    >
      <Text
        class={`font-mono text-(--text-11) ${
          props.isEmpty ? "text-placeholder" : props.isGate ? "font-semibold text-warn" : "text-muted-foreground"
        }`}
      >
        {String(props.count)}
      </Text>
    </View>
  );
}

function MiniCheckbox(props: {
  checked: boolean;
  tone: "blue" | "warn";
  disabled?: boolean;
  label: string;
  testID?: string;
  onToggle: () => void;
}) {
  return (
    <Press
      role="checkbox"
      accessibilityLabel={props.label}
      accessibilityState={{ checked: props.checked }}
      disabled={props.disabled}
      hitSlop={6}
      testID={props.testID}
      onPress={props.onToggle}
      class="p-0.5 rounded-[5px] items-center justify-center disabled:opacity-45"
    >
      <View
        class={`size-[15px] rounded-[4px] border items-center justify-center ${
          props.checked
            ? props.tone === "warn"
              ? "bg-warn border-warn"
              : "bg-blue border-blue"
            : "bg-card border-input hover:border-muted-foreground"
        }`}
      >
        <If when={props.checked}>
          <Text class="font-mono text-(--text-10-5) font-bold text-on-accent">✓</Text>
        </If>
      </View>
    </Press>
  );
}

function LiveDot(props: {
  info: LiveRun;
  canOpen: boolean;
  tip: string;
  onOpen: (session: string) => void;
}) {
  const isAmber = () => props.info.mode === "waiting" || props.info.run === "ship";
  const linkable = () => Boolean(props.info.session && props.canOpen);
  const inner = () => (
    <View
      class={`size-3.5 rounded-full border items-center justify-center ${
        isAmber() ? "border-warn bg-warn-soft" : "border-blue bg-selection"
      }`}
    >
      <View class={`size-1.5 rounded-full ${isAmber() ? "bg-warn" : "bg-blue"}`} />
    </View>
  );

  return (
    <If
      when={linkable()}
      else={
        <View accessibilityLabel={props.tip} class="p-0.5 items-center justify-center">
          {inner()}
        </View>
      }
    >
      <Press
        accessibilityLabel={props.tip}
        hitSlop={6}
        onPress={() => props.onOpen(props.info.session)}
        class="p-0.5 rounded-full hover:bg-hover items-center justify-center"
      >
        {inner()}
      </Press>
    </If>
  );
}

function FactoryWorkbench() {
  const rootWidth = signal(1024);
  const state = signal<FactoryState | null>(null);
  const pendingState = signal<FactoryState | null>(null);
  const actions = signal<string[]>([]);
  const chat = signal(false);
  const canOpenSession = signal(false);
  const chosenRepo = signal("");
  const workspaceRepo = signal("");
  const workspaceApplied = signal(false);

  const view = signal<"board" | "done">("board");
  const repoMenuOpen = signal(false);
  const coderMenuOpen = signal<RunKind | "">("");
  const coderOverrides = signal<Partial<Record<RunKind, CoderOverride>>>({});
  const trackDraft = signal("");

  const readyPicks = signal<Record<string, string[]>>({});
  const backlogPicks = signal<Record<string, string[]>>({});
  const expandedDoneInline = signal(false);
  const openArchiveMonths = signal<Record<string, boolean>>({});
  const copiedId = signal("");

  const openedKey = signal(""); // `${repo}::${itemId}`
  const activeTocIndex = signal(0);
  let drawerScroll: ScrollRef | null = null;
  const sectionOffsets = new Map<number, number>();

  const liveSessions = signal<Record<string, string>>({});
  let prevLiveSessions: Record<string, string> = {};
  const sessionsAnswered = signal(false);
  let watchedSig = "";

  let reqSeq = 0;
  const inFlight = signal<Record<string, InFlightAction>>({});
  const startedRuns = signal<Record<string, StartedRun>>({});
  const toastError = signal("");
  let toastTimer = 0;
  let autoRefreshTimer = 0;
  let copyTimer = 0;

  const post = (payload: Record<string, unknown>) => {
    host.post("canvas.message", JSON.stringify(payload));
  };

  const can = (name: string) => actions().includes(name);
  const repos = computed((): RepoBoard[] => {
    const s = state();
    return s && Array.isArray(s.repos) ? s.repos : [];
  });

  const currentRepo = computed((): RepoBoard | null => {
    const list = repos();
    if (!list.length) return null;
    const wanted = chosenRepo();
    if (wanted) {
      const exact = list.find((r) => r.repo === wanted);
      if (exact) return exact;
      const low = wanted.toLowerCase();
      const ci = list.find((r) => typeof r.repo === "string" && r.repo.toLowerCase() === low);
      if (ci) return ci;
    }
    return list[0] ?? null;
  });

  const wideLayout = computed(() => rootWidth() >= 880);

  function showToast(text: string) {
    clearTimeout(toastTimer);
    toastError.set(text);
    if (text) {
      toastTimer = setTimeout(() => toastError.set(""), 8000);
    }
  }

  function saveUIState(nextRepo = chosenRepo(), nextCoders = coderOverrides()) {
    post({ type: "ui_state", value: { repo: nextRepo, coders: nextCoders } });
  }

  function restoreCoderOverrides(raw: unknown) {
    if (!raw || typeof raw !== "object") return;
    const map = raw as Record<string, unknown>;
    const next: Partial<Record<RunKind, CoderOverride>> = {};
    for (const run of ["build", "review", "ship"] as const) {
      const entry = map[run];
      if (entry && typeof entry === "object" && typeof (entry as Record<string, unknown>).value === "string") {
        const rec = entry as Record<string, unknown>;
        next[run] = { value: normalizeCoder(rec.value), base: normalizeCoder(rec.base) };
      }
    }
    coderOverrides.set(next);
  }

  function pluginDefaultCoder(run: RunKind): string {
    const coders = state()?.coders;
    return coders && typeof coders === "object" ? normalizeCoder(coders[run]) : "";
  }

  function selectedCoder(run: RunKind): string {
    const base = pluginDefaultCoder(run);
    const ov = coderOverrides()[run];
    if (ov && normalizeCoder(ov.base) === base) {
      return normalizeCoder(ov.value);
    }
    return base;
  }

  function coderOptionsFor(run: RunKind) {
    const base = pluginDefaultCoder(run);
    const cur = selectedCoder(run);
    const emptyLabel = base ? "Unspecified" : "Default";
    const opts: { value: string; label: string; short: string; isPluginDefault: boolean }[] = [
      { value: "", label: emptyLabel, short: emptyLabel, isPluginDefault: !base },
    ];
    const known = new Set(CODER_PRESETS.map((p) => p.value));
    for (const extra of [base, cur]) {
      if (extra && !known.has(extra)) {
        known.add(extra);
        opts.push({ value: extra, label: extra, short: extra, isPluginDefault: extra === base });
      }
    }
    for (const preset of CODER_PRESETS) {
      opts.push({
        value: preset.value,
        label: preset.label,
        short: preset.short,
        isPluginDefault: preset.value === base,
      });
    }
    return opts;
  }

  function coderDisplayOf(run: RunKind, coderVal: string) {
    const val = normalizeCoder(coderVal);
    const found = coderOptionsFor(run).find((o) => o.value === val);
    if (found) return found;
    return val
      ? { value: val, label: val, short: val, isPluginDefault: false }
      : { value: "", label: "Default", short: "Default", isPluginDefault: true };
  }

  function coderArgFor(run: RunKind): string {
    const cur = selectedCoder(run);
    if (cur) return cur;
    return pluginDefaultCoder(run) ? "unspecified" : "default";
  }

  function setCoderChoice(run: RunKind, nextRaw: string) {
    const base = pluginDefaultCoder(run);
    const next = normalizeCoder(nextRaw);
    const updated = { ...coderOverrides() };
    if (next === base) {
      delete updated[run];
    } else {
      updated[run] = { value: next, base };
    }
    coderOverrides.set(updated);
    saveUIState(chosenRepo(), updated);
  }

  function flightsList(): InFlightAction[] {
    return Object.values(inFlight());
  }

  function hasAction(name: string, repoName = ""): boolean {
    return flightsList().some((f) => f.action === name && (!repoName || f.repo === repoName));
  }

  function hasExclusive(): boolean {
    return flightsList().some((f) => !isBgAction(f.action));
  }

  function isStoppingRun(repoName: string, run: RunKind): boolean {
    return flightsList().some(
      (f) => f.action === "stop" && (!repoName || f.repo === repoName) && f.args?.run === run,
    );
  }

  function syncWatch() {
    const keys = new Set<string>();
    for (const r of repos()) {
      for (const a of Array.isArray(r.active) ? r.active : []) {
        if (a && typeof a.session === "string" && a.session) keys.add(a.session);
      }
    }
    for (const rec of Object.values(startedRuns())) {
      if (rec && rec.session) keys.add(rec.session);
    }
    const list = [...keys].slice(0, 128);
    const sig = list.slice().sort().join("\n");
    if (sig === watchedSig) return;
    watchedSig = sig;
    post({ type: "watch", sessions: list });
  }

  function liveTipText(info: LiveRun, baseLabel: string, linkable: boolean): string {
    let text = baseLabel;
    if (info.mode === "waiting") {
      const prefix =
        info.waiting_kind === "approval"
          ? "Waiting for approval"
          : info.waiting_kind === "question"
            ? "Waiting for answer"
            : "Waiting for you";
      const summary = info.ask_summary.trim();
      text = summary ? `${prefix}: ${summary}` : prefix;
    }
    const coder = info.coder ? coderDisplayOf(info.run, info.coder).short : "";
    if (coder) text += ` · ${coder}`;
    const spend = formatSpend(info.usage);
    if (spend) text += ` · ${spend}`;
    if (linkable) text += " · open conversation";
    return text;
  }

  function liveRunsOf(repo: RepoBoard | null): { byRun: Map<RunKind, LiveRun>; byItem: Map<string, LiveRun> } {
    const byRun = new Map<RunKind, LiveRun>();
    const byItem = new Map<string, LiveRun>();
    if (!repo) return { byRun, byItem };

    const sessionsMap = liveSessions();
    const answered = sessionsAnswered();
    const nowSec = Date.now() / 1000;
    const rawList: ActiveRun[] = Array.isArray(repo.active)
      ? repo.active
      : (repo.running ?? [])
          .filter((r): r is RunKind => r === "build" || r === "review" || r === "ship")
          .map((run) => ({ run, items: [], since: 0 }));

    for (const a of rawList) {
      if (!a || !RUN_ING[a.run]) continue;
      const session = typeof a.session === "string" ? a.session : "";
      let mode: "running" | "waiting" = "running";
      if (session) {
        const st = sessionsMap[session];
        if (st === "waiting") mode = "waiting";
        else if (st === "running") mode = "running";
        else if (answered && nowSec - (Number(a.since) || 0) > 8) continue;
      }
      const items = Array.isArray(a.items) ? a.items.map(String) : [];
      byRun.set(a.run, {
        run: a.run,
        items,
        session,
        mode,
        waiting_kind: typeof a.waiting_kind === "string" ? a.waiting_kind : "",
        ask_summary: typeof a.ask_summary === "string" ? a.ask_summary : "",
        usage: a.usage && typeof a.usage === "object" ? a.usage : null,
        coder: normalizeCoder(a.coder),
      });
    }

    const at = Number(state()?.at) || 0;
    const startedMap = startedRuns();
    let dropKeys: string[] = [];

    for (const run of ["build", "review", "ship"] as const) {
      const key = `${repo.repo}:${run}`;
      const rec = startedMap[key];
      if (!rec) continue;
      const ageMs = Date.now() - rec.wall;
      const st = rec.session ? sessionsMap[rec.session] : "";
      const sessionStopped = rec.session && answered && ageMs > 8000 && st !== "running" && st !== "waiting";
      const boardMovedOn = at > rec.at && ageMs > 8000 && !byRun.has(run);
      if (sessionStopped || boardMovedOn || ageMs > 600_000) {
        dropKeys.push(key);
        continue;
      }
      if (!byRun.has(run)) {
        byRun.set(run, {
          run,
          items: rec.items ?? [],
          session: rec.session ?? "",
          mode: st === "waiting" ? "waiting" : "running",
          waiting_kind: "",
          ask_summary: "",
          usage: null,
          coder: rec.coder ?? "",
        });
      } else {
        const cur = byRun.get(run)!;
        if (!cur.session && rec.session) {
          cur.session = rec.session;
          if (st === "waiting") cur.mode = "waiting";
        }
        if (!cur.items.length && rec.items?.length) cur.items = rec.items;
        if (!cur.coder && rec.coder) cur.coder = rec.coder;
      }
    }

    if (dropKeys.length) {
      queueMicrotask(() => {
        const next = { ...untracked(startedRuns) };
        let changed = false;
        for (const k of dropKeys) {
          if (k in next) {
            delete next[k];
            changed = true;
          }
        }
        if (changed) startedRuns.set(next);
      });
    }

    for (const info of byRun.values()) {
      for (const id of info.items) {
        if (!byItem.has(id)) byItem.set(id, info);
      }
    }
    return { byRun, byItem };
  }

  const activeLive = computed(() => liveRunsOf(currentRepo()));

  function applyPendingWorkspaceRepo(): boolean {
    if (!chat() || !workspaceRepo() || workspaceApplied()) return false;
    const list = repos();
    if (!list.length) return false;
    workspaceApplied.set(true);
    const low = workspaceRepo().toLowerCase();
    const match = list.find((r) => typeof r.repo === "string" && r.repo.toLowerCase() === low);
    if (match && match.repo !== chosenRepo()) {
      chosenRepo.set(match.repo);
      return true;
    }
    return false;
  }

  function syncWorkspaceContext(ctx: unknown): boolean {
    if (!chat()) return false;
    const ws = (ctx as { workspace?: { git?: { repo?: string } | null } | null } | null)?.workspace;
    const raw = typeof ws?.git?.repo === "string" ? ws.git.repo.trim() : "";
    if (!raw) return false;
    if (raw.toLowerCase() !== workspaceRepo().toLowerCase()) {
      workspaceRepo.set(raw);
      workspaceApplied.set(false);
    }
    return applyPendingWorkspaceRepo();
  }

  const untrackedWorkspace = computed(() => {
    const candidate = workspaceRepo();
    if (!candidate || !REPO_RE.test(candidate)) return "";
    const low = candidate.toLowerCase();
    return repos().some((r) => typeof r.repo === "string" && r.repo.toLowerCase() === low) ? "" : candidate;
  });

  function ask(action: string, args: Record<string, unknown> = {}) {
    if (!untracked(() => can(action))) return;
    if (isBgAction(action)) {
      if (untracked(() => hasAction(action))) return;
      if (action === "status" && untracked(() => hasAction("refresh") || hasExclusive())) return;
    } else if (untracked(() => hasExclusive())) {
      return;
    }

    const reqId = `f${++reqSeq}`;
    const repoName = typeof args.repo === "string" ? args.repo : "";
    const timer = setTimeout(() => {
      const cur = untracked(inFlight);
      if (reqId in cur) {
        const next = { ...cur };
        delete next[reqId];
        inFlight.set(next);
      }
    }, 150_000);

    inFlight.set({
      ...untracked(inFlight),
      [reqId]: { action, repo: repoName, args, timer },
    });
    post({ action, args, req_id: reqId });
  }

  function needsV2Upgrade(s: FactoryState | null): boolean {
    if (!s) return false;
    if (s.version !== 2 && Array.isArray(s.repos) && s.repos.length > 0) return true;
    return Boolean(s.repos?.some((r) => !r.problem && !Array.isArray(r.items)));
  }

  function refreshIfOld() {
    if (!untracked(() => can("refresh")) || untracked(() => hasAction("refresh"))) return;
    const s = untracked(state);
    const at = Number(s?.at) || 0;
    if (needsV2Upgrade(s) || Date.now() / 1000 - at > STALE_SEC) {
      ask("refresh", {});
    }
  }

  function checkLocalStatus(includeEmpty = false) {
    if (!untracked(() => can("status"))) return;
    if (!includeEmpty && !untracked(repos).length) return;
    ask("status", {});
  }

  function scheduleAutoRefresh(delayMs = 700) {
    clearTimeout(autoRefreshTimer);
    autoRefreshTimer = setTimeout(() => {
      autoRefreshTimer = 0;
      if (untracked(() => can("refresh") && !hasAction("refresh"))) {
        ask("refresh", {});
      }
    }, delayMs);
  }

  const refreshInterval = setInterval(refreshIfOld, REFRESH_EVERY_MS);
  const statusInterval = setInterval(() => checkLocalStatus(false), STATUS_EVERY_MS);
  cleanup(() => {
    clearInterval(refreshInterval);
    clearInterval(statusInterval);
    clearTimeout(toastTimer);
    clearTimeout(autoRefreshTimer);
    clearTimeout(copyTimer);
  });

  function resolveLaunchedSession(action: string, repoName: string, directSession: unknown): string {
    if (typeof directSession === "string" && directSession) return directSession;
    const ll = state()?.last_launched;
    if (!ll || typeof ll !== "object") return "";
    if (ll.action !== action) return "";
    if (repoName && ll.repo && ll.repo !== repoName) return "";
    if (Date.now() / 1000 - (Number(ll.at) || 0) > 60) return "";
    return typeof ll.session === "string" ? ll.session : "";
  }

  function openSession(session: string) {
    if (session && canOpenSession()) {
      post({ type: "open_session", session });
    }
  }

  function copyId(label: string) {
    if (!label || label === "new") return;
    clearTimeout(copyTimer);
    copiedId.set(label);
    copyTimer = setTimeout(() => copiedId.set(""), 1300);
    try {
      void Clipboard.writeText(label).catch(() => {});
    } catch {
      // Clipboard capability is optional in sandboxed Canvas runtimes; labels also remain selectable.
    }
  }

  // Compute backlog move tokens identical to scripts/canvas.py resolve_backlog_moves
  function backlogTokenMap(items: BoardItem[]): Map<string, string> {
    const backlogItems = items.filter((it) => it.folder === "backlog");
    const counts = new Map<string, number>();
    for (const it of backlogItems) {
      const lbl = it.label.trim();
      counts.set(lbl, (counts.get(lbl) ?? 0) + 1);
    }
    const out = new Map<string, string>();
    for (const it of backlogItems) {
      const lbl = it.label.trim();
      let tok = "";
      if (NUMBERED_ID_RE.test(lbl) && (counts.get(lbl) ?? 0) <= 1) {
        tok = lbl;
      } else {
        const base = (it.file.split("/").pop() ?? "").trim();
        tok = base.endsWith(".md") ? base.slice(0, -3) : lbl || base;
      }
      if (MOVE_TOKEN_RE.test(tok)) {
        out.set(it.id, tok);
      }
    }
    return out;
  }

  const repoItems = computed((): BoardItem[] => {
    const r = currentRepo();
    return r && !r.problem && Array.isArray(r.items) ? r.items : [];
  });

  const itemsByStage = computed(() => {
    const grouped: Record<StageKey, BoardItem[]> = {
      backlog: [],
      new: [],
      review: [],
      ready: [],
      done: [],
    };
    for (const it of repoItems()) {
      if (grouped[it.folder]) grouped[it.folder].push(it);
    }
    return grouped;
  });

  const backlogTokens = computed(() => backlogTokenMap(repoItems()));

  const validBacklogSelection = computed((): string[] => {
    const r = currentRepo();
    if (!r) return [];
    const allowed = new Set(backlogTokens().values());
    return (backlogPicks()[r.repo] ?? []).filter((t) => allowed.has(t));
  });

  const validReadySelection = computed((): string[] => {
    const r = currentRepo();
    if (!r) return [];
    const allowed = new Set(
      itemsByStage()
        .ready.map((it) => it.label)
        .filter((lbl) => NUMBERED_ID_RE.test(lbl)),
    );
    return (readyPicks()[r.repo] ?? []).filter((id) => allowed.has(id));
  });

  function toggleBacklogToken(repoName: string, tok: string) {
    const cur = new Set(backlogPicks()[repoName] ?? []);
    cur.has(tok) ? cur.delete(tok) : cur.add(tok);
    backlogPicks.set({ ...backlogPicks(), [repoName]: [...cur] });
  }

  function toggleAllBacklog(repoName: string, allTokens: string[]) {
    const selected = validBacklogSelection();
    const next = selected.length < allTokens.length ? [...allTokens] : [];
    backlogPicks.set({ ...backlogPicks(), [repoName]: next });
  }

  function toggleReadyItem(repoName: string, label: string) {
    const cur = new Set(readyPicks()[repoName] ?? []);
    cur.has(label) ? cur.delete(label) : cur.add(label);
    readyPicks.set({ ...readyPicks(), [repoName]: [...cur] });
  }

  function toggleAllReady(repoName: string, allIds: string[]) {
    const selected = validReadySelection();
    const next = selected.length < allIds.length ? [...allIds] : [];
    readyPicks.set({ ...readyPicks(), [repoName]: next });
  }

  const archiveMonths = computed(() => {
    const doneList = [...itemsByStage().done].sort((a, b) => (b.changed || 0) - (a.changed || 0));
    const groups: { month: string; items: BoardItem[] }[] = [];
    const indexByMonth = new Map<string, number>();
    for (const it of doneList) {
      const month = it.changed_month || "Undated";
      const idx = indexByMonth.get(month);
      if (idx === undefined) {
        indexByMonth.set(month, groups.length);
        groups.push({ month, items: [it] });
      } else {
        groups[idx].items.push(it);
      }
    }
    return groups;
  });

  function isArchiveMonthOpen(month: string, index: number): boolean {
    const map = openArchiveMonths();
    if (month in map) return Boolean(map[month]);
    return index === 0;
  }

  function toggleArchiveMonth(month: string, index: number) {
    const cur = isArchiveMonthOpen(month, index);
    openArchiveMonths.set({ ...openArchiveMonths(), [month]: !cur });
  }

  const openedDetail = computed((): { repo: RepoBoard; item: BoardItem; moveToken: string } | null => {
    const key = openedKey();
    if (!key) return null;
    const sep = key.indexOf("::");
    if (sep <= 0) return null;
    const repoName = key.slice(0, sep);
    const itemId = key.slice(sep + 2);
    const repo = repos().find((r) => r.repo === repoName) ?? null;
    if (!repo || !Array.isArray(repo.items)) return null;
    const item = repo.items.find((it) => it.id === itemId) ?? null;
    if (!item) return null;
    const moveToken = repo.repo === currentRepo()?.repo ? (backlogTokens().get(item.id) ?? "") : "";
    return { repo, item, moveToken };
  });

  function openItemDrawer(item: BoardItem) {
    const r = currentRepo();
    if (!r) return;
    sectionOffsets.clear();
    batch(() => {
      repoMenuOpen.set(false);
      coderMenuOpen.set("");
      activeTocIndex.set(0);
      openedKey.set(`${r.repo}::${item.id}`);
    });
  }

  function closeItemDrawer() {
    batch(() => {
      openedKey.set("");
      const queued = pendingState();
      if (queued) {
        state.set(queued);
        pendingState.set(null);
        applyPendingWorkspaceRepo();
      }
    });
    syncWatch();
  }

  function jumpToSection(idx: number) {
    activeTocIndex.set(idx);
    const y = sectionOffsets.get(idx) ?? 0;
    drawerScroll?.scrollTo({ y: Math.max(0, y - 8), animated: !reduceMotion() });
  }

  function submitTrackRepo(explicitRepo = "") {
    const candidate = (explicitRepo || trackDraft()).trim();
    if (!REPO_RE.test(candidate) || hasAction("track")) return;
    ask("track", { repo: candidate });
  }

  function switchRepository(nextRepo: string) {
    repoMenuOpen.set(false);
    if (!nextRepo || nextRepo === chosenRepo()) return;
    batch(() => {
      chosenRepo.set(nextRepo);
      view.set("board");
      expandedDoneInline.set(false);
      coderMenuOpen.set("");
    });
    saveUIState(nextRepo, coderOverrides());
  }

  function handleActionReply(msg: Record<string, unknown>) {
    const action = String(msg.action ?? "");
    const rawReqId = msg.req_id;
    let key = typeof rawReqId === "string" || typeof rawReqId === "number" ? String(rawReqId) : "";
    const curFlights = untracked(inFlight);
    let rec: InFlightAction | undefined = key ? curFlights[key] : undefined;
    if (!rec) {
      for (const [k, v] of Object.entries(curFlights)) {
        if (v.action === action) {
          key = k;
          rec = v;
          break;
        }
      }
    }
    if (!rec && Object.keys(curFlights).length > 0) return;

    const finishedRepo = rec?.repo ?? "";
    const finishedArgs = rec?.args ?? {};
    if (rec && key) {
      clearTimeout(rec.timer);
      const next = { ...curFlights };
      delete next[key];
      inFlight.set(next);
    }

    if (msg.ok) {
      const session = resolveLaunchedSession(action, finishedRepo, msg.session);
      if (action === "ship" && finishedRepo) {
        const nextPicks = { ...untracked(readyPicks) };
        delete nextPicks[finishedRepo];
        readyPicks.set(nextPicks);
      } else if (action === "move" && finishedRepo) {
        const moved = Array.isArray(finishedArgs.items) ? finishedArgs.items.map(String) : [];
        const remain = (untracked(backlogPicks)[finishedRepo] ?? []).filter((t) => !moved.includes(t));
        backlogPicks.set({ ...untracked(backlogPicks), [finishedRepo]: remain });
        const detail = untracked(openedDetail);
        if (detail && detail.moveToken && moved.includes(detail.moveToken)) {
          closeItemDrawer();
        }
      } else if ((action === "build" || action === "review" || action === "ship") && finishedRepo) {
        const items = action === "ship" && Array.isArray(finishedArgs.items) ? finishedArgs.items.map(String) : [];
        const coder = typeof finishedArgs.coder === "string" ? normalizeCoder(finishedArgs.coder) : "";
        startedRuns.set({
          ...untracked(startedRuns),
          [`${finishedRepo}:${action}`]: {
            at: Number(untracked(state)?.at) || 0,
            wall: Date.now(),
            session,
            items,
            coder,
          },
        });
      } else if (action === "stop" && finishedRepo && typeof finishedArgs.run === "string") {
        const nextStarted = { ...untracked(startedRuns) };
        delete nextStarted[`${finishedRepo}:${finishedArgs.run}`];
        startedRuns.set(nextStarted);
      } else if (action === "track" && finishedRepo) {
        const match = untracked(repos).find(
          (r) => typeof r.repo === "string" && r.repo.toLowerCase() === finishedRepo.toLowerCase(),
        );
        const nextChosen = match ? match.repo : finishedRepo;
        batch(() => {
          trackDraft.set("");
          chosenRepo.set(nextChosen);
          view.set("board");
          repoMenuOpen.set(false);
        });
        saveUIState(nextChosen, untracked(coderOverrides));
      } else if (action === "untrack" && finishedRepo) {
        const curChosen = untracked(chosenRepo);
        if (curChosen && curChosen.toLowerCase() === finishedRepo.toLowerCase()) {
          const fallback =
            untracked(repos).find(
              (r) => typeof r.repo === "string" && r.repo.toLowerCase() !== finishedRepo.toLowerCase(),
            )?.repo ?? "";
          batch(() => {
            chosenRepo.set(fallback);
            view.set("board");
          });
          saveUIState(fallback, untracked(coderOverrides));
        }
      } else if (action === "clean" && session && untracked(canOpenSession)) {
        openSession(session);
      }
      syncWatch();
    } else if (msg.code !== "busy" && msg.code !== "cancelled" && action !== "status") {
      showToast(String(msg.error || `The action was refused (${String(msg.code || "failed")}).`));
    }
  }

  host.on("canvas.message", (raw) => {
    if (typeof raw !== "string") return;
    let msg: Record<string, unknown>;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") return;

    switch (msg.type) {
      case "init": {
        batch(() => {
          actions.set(Array.isArray(msg.actions) ? msg.actions.map(String) : []);
          const isChat = msg.chat !== false;
          chat.set(isChat);
          canOpenSession.set(typeof msg.can_open_session === "boolean" ? msg.can_open_session : isChat);
          state.set(msg.state && typeof msg.state === "object" ? (msg.state as FactoryState) : null);
          const ui = msg.ui_state && typeof msg.ui_state === "object" ? (msg.ui_state as Record<string, unknown>) : null;
          if (ui && typeof ui.repo === "string") chosenRepo.set(ui.repo);
          if (ui && ui.coders) restoreCoderOverrides(ui.coders);
          if (msg.context) syncWorkspaceContext(msg.context);
        });
        syncWatch();
        refreshIfOld();
        if (!hasAction("refresh")) checkLocalStatus(true);
        break;
      }
      case "state": {
        const next = msg.state && typeof msg.state === "object" ? (msg.state as FactoryState) : null;
        if (untracked(openedKey)) {
          pendingState.set(next);
        } else {
          batch(() => {
            state.set(next);
            applyPendingWorkspaceRepo();
          });
          syncWatch();
        }
        break;
      }
      case "context_changed": {
        if (syncWorkspaceContext(msg.context)) {
          view.set("board");
        }
        break;
      }
      case "sessions": {
        const nextSessions =
          msg.sessions && typeof msg.sessions === "object" ? (msg.sessions as Record<string, string>) : {};
        let settledAny = false;
        for (const [sess, prev] of Object.entries(prevLiveSessions)) {
          if (
            (prev === "running" || prev === "waiting") &&
            nextSessions[sess] !== "running" &&
            nextSessions[sess] !== "waiting"
          ) {
            settledAny = true;
            break;
          }
        }
        prevLiveSessions = { ...nextSessions };
        batch(() => {
          liveSessions.set(nextSessions);
          sessionsAnswered.set(true);
        });
        if (settledAny) scheduleAutoRefresh(700);
        break;
      }
      case "action": {
        handleActionReply(msg);
        break;
      }
    }
  });

  post({ type: "ready" });

  // ---- Stage Controls Renderer ----
  function renderCoderSelector(run: RunKind, locked: boolean, runningCoder: string | null = null): JSX.Element {
    if (runningCoder !== null) {
      const active = normalizeCoder(runningCoder);
      if (!active) return <View />;
      const disp = coderDisplayOf(run, active);
      return (
        <View
          accessibilityLabel={`${RUN_LABEL[run]} coder: ${disp.label}`}
          class="min-h-7 px-2.5 py-1 rounded-full border border-line bg-outline-bg items-center justify-center opacity-75"
        >
          <Text class="text-(--text-11-5) font-medium text-subtle">{disp.short}</Text>
        </View>
      );
    }

    const cur = selectedCoder(run);
    const base = pluginDefaultCoder(run);
    const disp = coderDisplayOf(run, cur);
    const suffix = cur ? (cur === base ? " (plugin default)" : "") : " (unspecified)";
    const tip = `${RUN_LABEL[run]} coder: ${disp.label}${suffix}`;
    const isOpen = () => coderMenuOpen() === run;

    return (
      <Popover
        open={isOpen()}
        onOpenChange={({ open }) => {
          if (!locked) coderMenuOpen.set(open ? run : "");
        }}
        placement="bottom"
        align="start"
        offset={5}
        margin={12}
        popupClass="w-[220px] rounded-(--radius-popover) border border-line bg-popover p-1.5 shadow-lg"
        trigger={
          <View
            role="button"
            accessibilityLabel={tip}
            accessibilityState={{ expanded: isOpen(), disabled: locked }}
            testID={`factory-coder-${run}`}
            onPress={() => {
              if (!locked) coderMenuOpen.set(isOpen() ? "" : run);
            }}
            class={`flex-row items-center gap-1 min-h-7 px-2.5 py-1 rounded-full border ${
              cur
                ? "border-line bg-outline-bg hover:bg-outline-bg-hover"
                : "border-line-soft bg-transparent hover:bg-hover"
            } ${locked ? "opacity-60" : ""}`}
          >
            <Text class={`text-(--text-11-5) font-medium ${cur ? "text-subtle" : "text-muted-foreground"}`}>
              {disp.short}
            </Text>
            <Text class="text-(--text-10-5) text-placeholder">{isOpen() ? "▴" : "▾"}</Text>
          </View>
        }
      >
        <View class="gap-0.5">
          <Each of={coderOptionsFor(run)} key={(opt) => opt.value || "__default"}>
            {(opt) => {
              const selected = () => opt().value === selectedCoder(run);
              return (
                <Press
                  role="option"
                  selected={selected()}
                  accessibilityLabel={opt().label}
                  testID={`factory-coder-opt-${run}-${opt().value || "default"}`}
                  onPress={() => {
                    setCoderChoice(run, opt().value);
                    coderMenuOpen.set("");
                  }}
                  class={`flex-row items-center justify-between gap-2 min-h-8 px-2.5 py-1 rounded-(--radius-control) ${
                    selected() ? "bg-selection" : "hover:bg-hover"
                  }`}
                >
                  <Text
                    class={`min-w-0 flex-1 text-(--text-12-5) ${
                      selected() ? "font-semibold text-foreground" : "font-medium text-subtle"
                    }`}
                  >
                    {opt().label}
                  </Text>
                  <View class="flex-row items-center gap-1.5">
                    <If when={opt().isPluginDefault && !!opt().value}>
                      <Text class="font-mono text-(--text-10-5) text-placeholder">default</Text>
                    </If>
                    <If when={selected()}>
                      <Text class="font-mono text-(--text-xs) font-bold text-blue">✓</Text>
                    </If>
                  </View>
                </Press>
              );
            }}
          </Each>
        </View>
      </Popover>
    );
  }

  function renderStopRunButton(repoName: string, run: RunKind, info: LiveRun | undefined): JSX.Element {
    if (!can("stop") || !info || !info.session || !info.session.startsWith("console:")) return <View />;
    const stopping = isStoppingRun(repoName, run);
    const locked = hasExclusive() && !stopping;
    const label = stopping ? `Stopping ${run}…` : `Stop ${run}`;
    return (
      <Press
        accessibilityLabel={label}
        disabled={stopping || locked}
        testID={`factory-stop-${run}`}
        onPress={() => ask("stop", { repo: repoName, run, session: info.session })}
        class="relative size-7 rounded-full border border-line-soft bg-outline-bg hover:bg-close hover:border-danger items-center justify-center disabled:opacity-45"
      >
        <View class="size-2.5 rounded-[2px] bg-danger" />
        <If when={stopping}>
          <NativeBorderBeam tone="amber" pill length={36} />
        </If>
      </Press>
    );
  }

  function renderRunningPill(
    run: RunKind,
    stage: StageKey,
    info: LiveRun | undefined,
    pending: boolean,
    isAmberTone: boolean,
    labelOverride = "",
  ): JSX.Element {
    const label = labelOverride || RUN_LABEL[run];
    const stageItems = itemsByStage()[stage];
    const cardAlreadyShows =
      !pending && Boolean(info && info.items.some((id) => stageItems.some((it) => it.label === id)));
    if (cardAlreadyShows) {
      return (
        <View class="min-h-7 px-3 py-1 rounded-full border border-line-soft items-center justify-center opacity-55">
          <Text class="text-(--text-xs) font-medium text-placeholder">{label}</Text>
        </View>
      );
    }

    const isWaiting = info?.mode === "waiting";
    const session = info?.session && canOpenSession() ? info.session : "";
    const baseTip = pending ? `Starting ${run}…` : `${RUN_LABEL[run]} running`;
    const tip = pending
      ? session
        ? `${baseTip} · open conversation`
        : baseTip
      : info
        ? liveTipText(info, baseTip, Boolean(session))
        : baseTip;
    const amber = isAmberTone || isWaiting;

    return (
      <Press
        accessibilityLabel={tip}
        busy
        disabled={!session}
        onPress={() => {
          if (session) openSession(session);
        }}
        class={`relative flex-row items-center gap-1.5 min-h-7 px-3 py-1 rounded-full border ${
          amber ? "border-line-soft bg-warn-soft" : "border-line-soft bg-selection"
        }`}
      >
        <If when={isWaiting}>
          <View class="size-1.5 rounded-full bg-warn" />
        </If>
        <Text class={`text-(--text-xs) font-medium ${amber ? "text-warn" : "text-blue"}`}>{label}</Text>
        <If when={!isWaiting}>
          <NativeBorderBeam tone={run === "ship" ? "amber" : "blue"} pill length={64} />
        </If>
      </Press>
    );
  }

  function renderStageActions(repo: RepoBoard, stage: StageKey): JSX.Element {
    const grouped = itemsByStage();
    const live = activeLive();
    const otherLocked = (actName: string) => hasExclusive() && !hasAction(actName, repo.repo);

    if (stage === "backlog") {
      const moveFlight = flightsList().find((f) => f.action === "move" && f.repo === repo.repo);
      if (moveFlight) {
        const to = moveFlight.args?.to === "stop" ? "Stop" : "To new";
        const count = Array.isArray(moveFlight.args?.items) ? moveFlight.args.items.length : 0;
        return (
          <View class="flex-row flex-wrap items-center gap-1.5">
            {renderRunningPill("build", "backlog", undefined, true, false, `${to}${count ? ` (${count})` : ""}`)}
          </View>
        );
      }
      const allMoveTokens = [...backlogTokens().values()];
      if (!can("move") || !allMoveTokens.length) return <View />;
      const selected = validBacklogSelection();
      const n = selected.length;
      const locked = otherLocked("move");
      return (
        <View class="flex-row flex-wrap items-center gap-1.5">
          <Press
            disabled={!n || locked}
            testID="factory-move-new"
            accessibilityLabel={n ? `Move ${n} backlog items to new` : "Tick items below to move to new/"}
            onPress={() => ask("move", { repo: repo.repo, to: "new", items: selected })}
            class={`min-h-7 px-3 py-1 rounded-full border items-center justify-center disabled:opacity-45 ${
              n ? "border-blue bg-selection hover:bg-outline-bg-hover" : "border-line-soft bg-transparent"
            }`}
          >
            <Text class={`text-(--text-xs) font-medium ${n ? "text-blue" : "text-placeholder"}`}>
              {n ? `To new (${n})` : "To new"}
            </Text>
          </Press>
          <Press
            disabled={!n || locked}
            testID="factory-move-stop"
            accessibilityLabel={n ? `Move ${n} backlog items to stop` : "Tick items below to move to stop/"}
            onPress={() => ask("move", { repo: repo.repo, to: "stop", items: selected })}
            class="min-h-7 px-3 py-1 rounded-full border border-line bg-outline-bg hover:bg-outline-bg-hover items-center justify-center disabled:opacity-45"
          >
            <Text class={`text-(--text-xs) font-medium ${n ? "text-subtle" : "text-placeholder"}`}>
              {n ? `Stop (${n})` : "Stop"}
            </Text>
          </Press>
          <If when={allMoveTokens.length > 1}>
            <Press
              disabled={locked}
              testID="factory-pick-backlog-all"
              onPress={() => toggleAllBacklog(repo.repo, allMoveTokens)}
              class="min-h-7 px-2.5 py-1 rounded-full hover:bg-hover items-center justify-center disabled:opacity-45"
            >
              <Text class="text-(--text-11-5) font-medium text-muted-foreground">
                {n === allMoveTokens.length ? "Clear" : "All"}
              </Text>
            </Press>
          </If>
        </View>
      );
    }

    if (stage === "new" || stage === "review") {
      const run: RunKind = stage === "new" ? "build" : "review";
      const pending = hasAction(run, repo.repo);
      const info = live.byRun.get(run);
      if (pending || info) {
        const runningCoder = pending ? selectedCoder(run) : info?.coder || "";
        return (
          <View class="flex-row flex-wrap items-center gap-1.5">
            {renderRunningPill(run, stage, info, pending, false)}
            {!pending ? renderStopRunButton(repo.repo, run, info) : <View />}
            {renderCoderSelector(run, true, runningCoder)}
          </View>
        );
      }
      if (!can(run) || !grouped[stage].length) return <View />;
      const locked = otherLocked(run);
      return (
        <View class="flex-row flex-wrap items-center gap-1.5">
          <Press
            disabled={locked}
            testID={`factory-act-${run}`}
            onPress={() => ask(run, { repo: repo.repo, coder: coderArgFor(run) })}
            class="min-h-7 px-3 py-1 rounded-full border border-line bg-outline-bg hover:bg-outline-bg-hover hover:border-outline-line-hover items-center justify-center disabled:opacity-45"
          >
            <Text class="text-(--text-xs) font-medium text-subtle">{RUN_LABEL[run]}</Text>
          </Press>
          {renderCoderSelector(run, locked)}
        </View>
      );
    }

    if (stage === "ready") {
      const readyShippable = grouped.ready.filter((it) => NUMBERED_ID_RE.test(it.label));
      const pending = hasAction("ship", repo.repo);
      const shipLive = live.byRun.get("ship");
      const selected = validReadySelection();
      if (pending || shipLive) {
        const count = shipLive?.items?.length || selected.length;
        const runningCoder = pending ? selectedCoder("ship") : shipLive?.coder || "";
        return (
          <View class="flex-row flex-wrap items-center gap-1.5">
            {renderRunningPill("ship", "ready", shipLive, pending, true, `Ship${count ? ` (${count})` : ""}`)}
            {!pending ? renderStopRunButton(repo.repo, "ship", shipLive) : <View />}
            {renderCoderSelector("ship", true, runningCoder)}
          </View>
        );
      }
      if (!can("ship") || !readyShippable.length) return <View />;
      const n = selected.length;
      const locked = otherLocked("ship");
      const allIds = readyShippable.map((it) => it.label);
      return (
        <View class="flex-row flex-wrap items-center gap-1.5">
          <Press
            disabled={!n || locked}
            testID="factory-act-ship"
            accessibilityLabel={n ? `Ship ${n} ready items` : "Tick items below to ship"}
            onPress={() => ask("ship", { repo: repo.repo, items: selected, coder: coderArgFor("ship") })}
            class={`min-h-7 px-3 py-1 rounded-full border items-center justify-center disabled:opacity-45 ${
              n ? "border-warn bg-warn-soft hover:bg-outline-bg-hover" : "border-line-soft bg-transparent"
            }`}
          >
            <Text class={`text-(--text-xs) font-medium ${n ? "text-warn" : "text-placeholder"}`}>
              {n ? `Ship (${n})` : "Ship"}
            </Text>
          </Press>
          {renderCoderSelector("ship", locked)}
          <If when={allIds.length > 1}>
            <Press
              disabled={locked}
              testID="factory-pick-ready-all"
              onPress={() => toggleAllReady(repo.repo, allIds)}
              class="min-h-7 px-2.5 py-1 rounded-full hover:bg-hover items-center justify-center disabled:opacity-45"
            >
              <Text class="text-(--text-11-5) font-medium text-muted-foreground">
                {n === allIds.length ? "Clear" : "All"}
              </Text>
            </Press>
          </If>
        </View>
      );
    }

    return <View />;
  }

  // ---- Item Card Renderer ----
  function renderBoardItem(repo: RepoBoard, item: BoardItem): JSX.Element {
    const liveInfo = () => activeLive().byItem.get(item.label);
    const isWaiting = () => liveInfo()?.mode === "waiting";
    const isShip = () => liveInfo()?.run === "ship";
    const isActive = () => Boolean(liveInfo());

    const backlogTok = () => (item.folder === "backlog" ? (backlogTokens().get(item.id) ?? "") : "");
    const showBacklogCheck = () => Boolean(item.folder === "backlog" && can("move") && backlogTok());
    const showReadyCheck = () =>
      Boolean(item.folder === "ready" && can("ship") && NUMBERED_ID_RE.test(item.label));

    const isBacklogChecked = () => validBacklogSelection().includes(backlogTok());
    const isReadyChecked = () => validReadySelection().includes(item.label);
    const isMoving = () => hasAction("move", repo.repo);
    const isShipping = () => hasAction("ship", repo.repo) || Boolean(activeLive().byRun.get("ship"));

    return (
      <View
        class={`relative gap-1 rounded-(--radius-control) border px-2.5 py-2 ${
          isWaiting()
            ? "border-warn bg-warn-soft"
            : isActive()
              ? isShip()
                ? "border-line-soft bg-warn-soft"
                : "border-line-soft bg-selection"
              : "border-transparent hover:bg-hover-soft"
        }`}
      >
        <View class="flex-row flex-wrap items-center justify-between gap-1.5">
          <View class="flex-row items-center gap-1.5 min-w-0">
            <If when={showBacklogCheck()}>
              <MiniCheckbox
                checked={isBacklogChecked()}
                tone="blue"
                disabled={isMoving()}
                label={`Select ${backlogTok()}`}
                testID={`factory-check-backlog-${backlogTok()}`}
                onToggle={() => toggleBacklogToken(repo.repo, backlogTok())}
              />
            </If>
            <If when={showReadyCheck()}>
              <MiniCheckbox
                checked={isReadyChecked()}
                tone="warn"
                disabled={isShipping()}
                label={`Ship ${item.label}`}
                testID={`factory-check-ready-${item.label}`}
                onToggle={() => toggleReadyItem(repo.repo, item.label)}
              />
            </If>
            <If
              when={item.label !== "new"}
              else={<Text class="font-mono text-(--text-11-5) text-muted-foreground">new</Text>}
            >
              <Press
                accessibilityLabel={`Copy ${item.label}`}
                hitSlop={4}
                onPress={() => copyId(item.label)}
                class="px-1 py-0.5 -mx-1 rounded-[4px] hover:bg-hover"
              >
                <Text
                  class={`font-mono text-(--text-11-5) font-medium ${
                    copiedId() === item.label ? "text-ok" : "text-muted-foreground"
                  }`}
                >
                  {copiedId() === item.label ? `✓ ${item.label}` : item.label}
                </Text>
              </Press>
            </If>
            <If when={item.round > 1}>
              <Text class="text-(--text-11-5) text-placeholder">{`· round ${item.round}`}</Text>
            </If>
          </View>

          <View class="flex-row items-center gap-1.5">
            <If when={liveInfo()}>
              {(info) => (
                <LiveDot
                  info={info()}
                  canOpen={canOpenSession()}
                  tip={liveTipText(info(), `${RUN_ING[info().run]} now`, Boolean(info().session && canOpenSession()))}
                  onOpen={openSession}
                />
              )}
            </If>
            <Text class="font-mono text-(--text-11-5) text-placeholder">{item.age}</Text>
          </View>
        </View>

        <Press
          accessibilityLabel={item.title}
          testID={`factory-item-${item.label}-${item.id}`}
          onPress={() => openItemDrawer(item)}
          class="items-start"
        >
          <Text
            class={`text-(--text-13-5) ${
              item.folder === "done" ? "font-normal text-subtle" : "font-medium text-foreground"
            }`}
          >
            {item.title}
          </Text>
        </Press>

        <If when={item.turn === "you" && item.folder !== "ready" && !!item.ask}>
          <Text class="text-(--text-xs) text-warn">{item.ask}</Text>
        </If>
        <If when={item.problems?.length > 0}>
          <Text class="text-(--text-xs) text-danger">Check the file</Text>
        </If>

        <If when={isActive() && !isWaiting()}>
          <NativeBorderBeam tone={isShip() ? "amber" : "blue"} length={110} />
        </If>
      </View>
    );
  }

  // ---- Stage Column / Section Renderer ----
  function renderStageColumn(repo: RepoBoard, stageMeta: (typeof STAGES)[number], index: number): JSX.Element {
    const items = () => itemsByStage()[stageMeta.key];
    const isEmpty = () => items().length === 0;
    const isGate = () => stageMeta.role === "gate" || items().some((it) => it.turn === "you");
    const isLive = () => {
      const live = activeLive();
      if (stageMeta.key === "new" && (hasAction("build", repo.repo) || live.byRun.has("build"))) return true;
      if (stageMeta.key === "review" && (hasAction("review", repo.repo) || live.byRun.has("review"))) return true;
      if (stageMeta.key === "ready" && (hasAction("ship", repo.repo) || live.byRun.has("ship"))) return true;
      return items().some((it) => live.byItem.has(it.label));
    };
    const shownItems = () => {
      if (stageMeta.key !== "done") return items();
      return expandedDoneInline() ? items() : items().slice(0, DONE_SHOWN);
    };
    const hiddenDoneCount = () => (stageMeta.key === "done" ? Math.max(0, items().length - DONE_SHOWN) : 0);
    const avgStay = () => repo.avg?.[stageMeta.key] ?? "";
    const isLast = index === STAGES.length - 1;

    return (
      <View
        testID={`factory-stage-${stageMeta.key}`}
        class={wideLayout() ? `min-w-0 flex-1 ${isLast ? "" : "pr-4"}` : "self-stretch"}
      >
        <If when={wideLayout()}>
          <View class={`flex-row items-center h-3.5 ${isLast ? "" : "-mr-4"}`}>
            <StageNode role={stageMeta.role} isGate={isGate()} isLive={isLive()} isEmpty={isEmpty()} />
            <If when={!isLast}>
              <View
                class={`flex-1 ml-1 border-t ${
                  stageMeta.role === "parked" ? "border-dashed border-line" : "border-line"
                }`}
              />
            </If>
          </View>
        </If>

        <View
          class={`gap-2 ${
            wideLayout()
              ? "ml-[4px] pl-3.5 pt-2.5 pb-1 border-l border-line-faint"
              : "pl-3.5 py-2 border-l border-line-soft"
          }`}
        >
          <View class="gap-0.5">
            <View class="flex-row items-center justify-between gap-2">
              <View class="flex-row items-center gap-2 min-w-0 flex-1">
                <If when={!wideLayout()}>
                  <StageNode role={stageMeta.role} isGate={isGate()} isLive={isLive()} isEmpty={isEmpty()} />
                </If>
                <Text
                  class={`text-(--text-13) font-semibold ${
                    stageMeta.role === "side" ? "text-subtle" : "text-foreground"
                  }`}
                >
                  {stageMeta.title}
                </Text>
              </View>
              <CountBadge count={items().length} isGate={isGate() && !isEmpty()} isEmpty={isEmpty()} />
            </View>
            <If when={!!avgStay()}>
              <Text class="text-(--text-11-5) text-placeholder">{`avg stay ${avgStay()}`}</Text>
            </If>
          </View>

          {renderStageActions(repo, stageMeta.key)}

          <If when={shownItems().length > 0}>
            <View class="gap-1 pt-0.5">
              <Each of={shownItems()} key={(it) => `${it.folder}-${it.id}`}>
                {(it) => renderBoardItem(repo, it())}
              </Each>
            </View>
          </If>

          <If when={stageMeta.key === "done" && hiddenDoneCount() > 0}>
            <Press
              testID="factory-open-done-archive"
              onPress={() => view.set("done")}
              class="self-start py-1"
            >
              <Text class="text-(--text-xs) font-medium text-muted-foreground underline">
                {`All ${items().length} done →`}
              </Text>
            </Press>
          </If>
        </View>
      </View>
    );
  }

  // ---- Repository Switcher Popover ----
  function renderRepoHeader(repo: RepoBoard | null): JSX.Element {
    const all = repos();
    const canShowMenu = () =>
      all.length >= 2 ||
      (all.length === 1 && (can("track") || Boolean(can("untrack") && all[0]?.tracked && !all[0]?.has_local)));
    const titleText = () => (repo ? repo.name : "Factory");

    return (
      <If
        when={canShowMenu()}
        else={<Text class="text-(--text-13-5) font-semibold text-foreground">{titleText()}</Text>}
      >
        <Popover
          open={repoMenuOpen()}
          onOpenChange={({ open }) => repoMenuOpen.set(open)}
          placement="bottom"
          align="start"
          offset={6}
          margin={12}
          popupClass="w-[310px] rounded-(--radius-popover) border border-line bg-popover p-1.5 shadow-lg"
          trigger={
            <View
              role="button"
              accessibilityLabel={`Repository: ${titleText()}`}
              accessibilityState={{ expanded: repoMenuOpen() }}
              testID="factory-repo-trigger"
              onPress={() => repoMenuOpen.set(!untracked(repoMenuOpen))}
              class={`flex-row items-center gap-1.5 min-h-7 px-2 py-1 -ml-2 rounded-(--radius-control) border ${
                repoMenuOpen() ? "border-line bg-selection" : "border-transparent hover:bg-hover hover:border-line-soft"
              }`}
            >
              <Text class="text-(--text-13-5) font-semibold text-foreground">{titleText()}</Text>
              <Text class="text-(--text-11) text-muted-foreground">{repoMenuOpen() ? "▴" : "▾"}</Text>
            </View>
          }
        >
          <View class="gap-1">
            <Scroll scrollbar={false} class="max-h-[280px]">
              <View class="gap-0.5">
                <Each of={all} key={(r) => r.repo}>
                  {(r) => {
                    const sharedName = () => all.filter((x) => x.name === r().name).length > 1;
                    const label = () => (sharedName() ? r().repo : r().name);
                    const isSelected = () => Boolean(repo && r().repo === repo.repo);
                    const rLive = () => liveRunsOf(r());
                    const anyWait = () => [...rLive().byRun.values()].some((x) => x.mode === "waiting");
                    const anyActive = () =>
                      rLive().byRun.size > 0 ||
                      (["build", "review", "ship"] as const).some((k) => hasAction(k, r().repo));
                    const canDrop = () => Boolean(can("untrack") && r().tracked && !r().has_local);

                    return (
                      <View class="flex-row items-center gap-1">
                        <Press
                          role="option"
                          selected={isSelected()}
                          testID={`factory-repo-opt-${r().repo}`}
                          onPress={() => switchRepository(r().repo)}
                          class={`min-w-0 flex-1 flex-row items-center justify-between gap-2 min-h-8 px-2.5 py-1.5 rounded-(--radius-control) ${
                            isSelected() ? "bg-selection" : "hover:bg-hover"
                          }`}
                        >
                          <Text
                            class={`min-w-0 flex-1 text-(--text-13) ${
                              isSelected() ? "font-semibold text-foreground" : "font-medium text-subtle"
                            }`}
                          >
                            {label()}
                          </Text>
                          <View class="flex-row items-center gap-1.5">
                            <If when={anyWait()}>
                              <View class="size-1.5 rounded-full bg-warn" />
                            </If>
                            <If when={!anyWait() && anyActive()}>
                              <View class="size-1.5 rounded-full bg-blue" />
                            </If>
                            <If
                              when={!r().problem}
                              else={<Text class="font-mono text-(--text-11-5) font-semibold text-danger">!</Text>}
                            >
                              <SummaryCapsule counts={countsOf(r())} />
                            </If>
                          </View>
                        </Press>

                        <If when={canDrop()}>
                          <Press
                            accessibilityLabel={`Stop tracking ${r().repo}`}
                            disabled={hasExclusive()}
                            testID={`factory-untrack-${r().repo}`}
                            onPress={() => {
                              repoMenuOpen.set(false);
                              ask("untrack", { repo: r().repo });
                            }}
                            class="size-7 rounded-full hover:bg-close items-center justify-center disabled:opacity-45"
                          >
                            <Text class="text-(--text-xs) text-placeholder hover:text-danger">×</Text>
                          </Press>
                        </If>
                      </View>
                    );
                  }}
                </Each>
              </View>
            </Scroll>

            <If when={can("track")}>
              <View class="border-t border-line-soft pt-1.5 gap-1.5">
                <If when={!!untrackedWorkspace()}>
                  <Press
                    disabled={hasAction("track")}
                    testID="factory-track-workspace-menu"
                    onPress={() => submitTrackRepo(untrackedWorkspace())}
                    class="flex-row items-center justify-between gap-2 min-h-8 px-2.5 py-1 rounded-(--radius-control) hover:bg-hover disabled:opacity-45"
                  >
                    <Text class="min-w-0 flex-1 text-(--text-xs) font-medium text-blue">
                      {`+ Track ${untrackedWorkspace()}`}
                    </Text>
                    <Text class="font-mono text-(--text-10-5) text-placeholder">workspace</Text>
                  </Press>
                </If>
                <View class="flex-row items-center gap-1.5 px-0.5">
                  <Input
                    class="min-w-0 flex-1 min-h-8"
                    value={trackDraft()}
                    placeholder="owner/repo"
                    maxLength={120}
                    readonly={hasAction("track")}
                    testID="factory-track-input"
                    onChange={({ value }) => trackDraft.set(value)}
                    onSubmit={() => submitTrackRepo()}
                    submitBehavior="submit"
                  />
                  <Button
                    label={hasAction("track") ? "…" : "Track"}
                    variant="outlined"
                    class="min-h-8 px-3 py-1"
                    disabled={!REPO_RE.test(trackDraft().trim()) || hasAction("track")}
                    testID="factory-track-submit"
                    onPress={() => submitTrackRepo()}
                  />
                </View>
              </View>
            </If>
          </View>
        </Popover>
      </If>
    );
  }

  // ---- Review & Markdown Section Body Renderer ----
  function renderSectionBody(sec: ItemSection): JSX.Element {
    if (sec.kind !== "review") {
      return <TextView selectable markdown={sec.body} />;
    }
    const parsed = parseReviewSection(sec.body);
    const hasStructured = Boolean(parsed.verdict || parsed.head || parsed.fix.length || parsed.notes.length);
    if (!hasStructured) {
      return <TextView selectable markdown={sec.body} />;
    }
    return (
      <View class="gap-2.5">
        <If when={!!parsed.verdict || !!parsed.head}>
          <View class="flex-row flex-wrap items-center gap-2">
            <If when={!!parsed.verdict}>
              <View
                class={`min-h-[22px] px-2.5 py-0.5 rounded-full border items-center justify-center ${
                  parsed.verdict === "pass" ? "border-line-faint bg-muted" : "border-line-soft bg-close"
                }`}
              >
                <Text
                  class={`font-mono text-(--text-11-5) font-semibold ${
                    parsed.verdict === "pass" ? "text-ok" : "text-danger"
                  }`}
                >
                  {`Verdict: ${parsed.verdict}`}
                </Text>
              </View>
            </If>
            <If when={!!parsed.head}>
              <Text class="font-mono text-(--text-11-5) text-muted-foreground select-text">
                {`Reviewed ${parsed.head}`}
              </Text>
            </If>
          </View>
        </If>

        <If when={parsed.fix.length > 0}>
          <View class="gap-1.5">
            <Text class="text-(--text-xs) font-semibold text-muted-foreground">To fix</Text>
            <Each of={parsed.fix} key={(_, i) => `fix-${i}`}>
              {(entry) => (
                <View class="flex-row items-start gap-2">
                  <If when={!!entry().sev}>
                    <View
                      class={`min-w-7 min-h-[18px] px-1.5 py-0.5 rounded-[4px] items-center justify-center ${
                        entry().sev === "P0" || entry().sev === "P1" ? "bg-close" : "bg-muted"
                      }`}
                    >
                      <Text
                        class={`font-mono text-(--text-10-5) font-semibold ${
                          entry().sev === "P0" || entry().sev === "P1" ? "text-danger" : "text-muted-foreground"
                        }`}
                      >
                        {entry().sev}
                      </Text>
                    </View>
                  </If>
                  <View class="min-w-0 flex-1">
                    <TextView selectable markdown={entry().text} />
                  </View>
                </View>
              )}
            </Each>
          </View>
        </If>

        <If when={parsed.notes.length > 0}>
          <View class="gap-1.5">
            <Text class="text-(--text-xs) font-semibold text-muted-foreground">Notes</Text>
            <Each of={parsed.notes} key={(_, i) => `note-${i}`}>
              {(entry) => (
                <View class="flex-row items-start gap-2">
                  <If when={!!entry().sev}>
                    <View class="min-w-7 min-h-[18px] px-1.5 py-0.5 rounded-[4px] bg-muted items-center justify-center">
                      <Text class="font-mono text-(--text-10-5) font-semibold text-muted-foreground">
                        {entry().sev}
                      </Text>
                    </View>
                  </If>
                  <View class="min-w-0 flex-1">
                    <TextView selectable markdown={entry().text} />
                  </View>
                </View>
              )}
            </Each>
          </View>
        </If>

        <If when={!!parsed.restMarkdown}>
          <TextView selectable markdown={parsed.restMarkdown} />
        </If>
      </View>
    );
  }

  return (
    <View
      onLayout={({ bounds }) => rootWidth.set(bounds.size.width)}
      class="flex-1 bg-card"
      testID="factory-root"
    >
      <Scroll class="flex-1" contentClass="p-4 pb-10 max-w-[1280px] w-full self-center gap-4">
        {/* Error Toast Banner */}
        <If when={!!toastError()}>
          <Card class="flex-row items-center justify-between gap-2 border-line-soft bg-close px-3 py-2" testID="factory-toast">
            <Text class="min-w-0 flex-1 text-(--text-xs) font-medium text-danger">{toastError()}</Text>
            <Press
              accessibilityLabel="Dismiss error"
              onPress={() => showToast("")}
              class="px-2 py-0.5 rounded-(--radius-control) hover:bg-hover"
            >
              <Text class="text-(--text-xs) font-medium text-danger">Dismiss</Text>
            </Press>
          </Card>
        </If>

        {/* ROUTE 1: MAIN BOARD */}
        <If
          when={view() === "board"}
          else={
            /* ROUTE 2: DEDICATED DONE ARCHIVE */
            <View class="gap-4" testID="factory-done-page">
              <View class="flex-row items-center gap-2 pb-2.5 border-b border-line-soft">
                <Press
                  accessibilityLabel="Back to the board"
                  testID="factory-done-back"
                  onPress={() => view.set("board")}
                  class="size-7 -ml-1 rounded-full hover:bg-hover items-center justify-center"
                >
                  <Text class="text-(--text-sm) font-semibold text-subtle">←</Text>
                </Press>
                <View class="flex-row items-center gap-1.5 min-w-0 flex-1">
                  <Text class="text-(--text-13-5) font-semibold text-foreground">
                    {currentRepo()?.name ?? "Factory"}
                  </Text>
                  <Text class="text-(--text-13-5) text-placeholder">·</Text>
                  <Text class="text-(--text-13-5) font-semibold text-foreground">Done</Text>
                  <View class="ml-1 rounded-full border border-line-faint bg-muted px-2 py-0.5 min-h-[22px] items-center justify-center">
                    <Text class="font-mono text-(--text-11) text-ok">{String(countsOf(currentRepo())[2])}</Text>
                  </View>
                </View>
                <If when={!!currentRepo()?.drawn}>
                  <Text
                    class={`text-(--text-11) ${currentRepo()?.note ? "text-warn" : "text-placeholder"}`}
                  >
                    {currentRepo()?.drawn ?? ""}
                  </Text>
                </If>
              </View>

              <View class="max-w-[760px] gap-2">
                <Each of={archiveMonths()} key={(g) => g.month}>
                  {(group, idx) => {
                    const open = () => isArchiveMonthOpen(group().month, idx());
                    return (
                      <Card class="px-3.5 py-2.5">
                        <Collapsible
                          open={open()}
                          reveal
                          class="gap-2"
                          content={
                            <View class="border-t border-line-soft pt-1">
                              <Each of={group().items} key={(it) => it.id}>
                                {(it, rowIdx) => (
                                  <View
                                    class={`flex-row items-baseline gap-3 py-2 ${
                                      rowIdx() ? "border-t border-line-faint" : ""
                                    }`}
                                  >
                                    <Press
                                      accessibilityLabel={`Copy ${it().label}`}
                                      onPress={() => copyId(it().label)}
                                      class="min-w-[54px] items-start"
                                    >
                                      <Text
                                        class={`font-mono text-(--text-11-5) ${
                                          copiedId() === it().label ? "text-ok" : "text-muted-foreground"
                                        }`}
                                      >
                                        {copiedId() === it().label ? `✓ ${it().label}` : it().label}
                                      </Text>
                                    </Press>
                                    <Press
                                      accessibilityLabel={it().title}
                                      onPress={() => openItemDrawer(it())}
                                      class="min-w-0 flex-1 items-start"
                                    >
                                      <Text class="text-(--text-13-5) text-subtle hover:text-foreground">
                                        {it().title}
                                      </Text>
                                    </Press>
                                    <Text class="font-mono text-(--text-11-5) text-muted-foreground">
                                      {it().changed_date}
                                    </Text>
                                  </View>
                                )}
                              </Each>
                            </View>
                          }
                        >
                          <View
                            role="button"
                            accessibilityState={{ expanded: open() }}
                            onPress={() => toggleArchiveMonth(group().month, idx())}
                            class="flex-row items-center justify-between gap-2 py-1"
                          >
                            <Text class="text-(--text-13-5) font-semibold text-foreground">{group().month}</Text>
                            <View class="flex-row items-center gap-2">
                              <CountBadge count={group().items.length} isGate={false} isEmpty={false} />
                              <Text class="text-(--text-11) text-placeholder">{open() ? "▴" : "▾"}</Text>
                            </View>
                          </View>
                        </Collapsible>
                      </Card>
                    );
                  }}
                </Each>
                <If when={!archiveMonths().length}>
                  <Empty title="No completed items yet." />
                </If>
              </View>
            </View>
          }
        >
          {/* Top Header */}
          <View class="flex-row flex-wrap items-center justify-between gap-2 pb-2.5 border-b border-line-soft">
            <View class="flex-row items-center gap-2 min-w-0">
              {renderRepoHeader(currentRepo())}
              <If when={Boolean(currentRepo() && !currentRepo()?.problem)}>
                <SummaryCapsule
                  counts={countsOf(currentRepo())}
                  tip={currentRepo()?.sum_tip}
                  testID="factory-summary"
                />
              </If>
            </View>

            <View class="flex-row items-center gap-1.5">
              <If when={!!currentRepo()?.drawn}>
                <Text
                  accessibilityLabel={
                    currentRepo()?.note
                      ? `${currentRepo()?.note} (${currentRepo()?.drawn_full || currentRepo()?.drawn})`
                      : `Updated ${currentRepo()?.drawn_full || currentRepo()?.drawn}`
                  }
                  class={`mr-1 text-(--text-11) ${currentRepo()?.note ? "text-warn" : "text-placeholder"}`}
                >
                  {currentRepo()?.drawn ?? ""}
                </Text>
              </If>

              <If when={can("refresh")}>
                <Press
                  accessibilityLabel={hasAction("refresh") ? "Refreshing…" : "Refresh"}
                  busy={hasAction("refresh")}
                  disabled={hasAction("refresh")}
                  testID="factory-refresh"
                  onPress={() => ask("refresh", {})}
                  class="relative min-h-7 px-2.5 py-1 rounded-full border border-line-soft bg-outline-bg hover:bg-outline-bg-hover items-center justify-center disabled:opacity-65"
                >
                  <Text class="text-(--text-11-5) font-medium text-subtle">
                    {hasAction("refresh") ? "Syncing…" : "Refresh"}
                  </Text>
                  <If when={hasAction("refresh")}>
                    <NativeBorderBeam tone="blue" pill length={48} />
                  </If>
                </Press>
              </If>

              <If when={can("clean") && repos().length > 0}>
                <Press
                  accessibilityLabel={hasAction("clean") ? "Starting clean up…" : "Clean up leftovers"}
                  busy={hasAction("clean")}
                  disabled={hasExclusive() && !hasAction("clean")}
                  testID="factory-clean"
                  onPress={() => ask("clean", {})}
                  class="relative min-h-7 px-2.5 py-1 rounded-full border border-line-soft bg-transparent hover:bg-hover items-center justify-center disabled:opacity-45"
                >
                  <Text class="text-(--text-11-5) font-medium text-muted-foreground">Clean</Text>
                  <If when={hasAction("clean")}>
                    <NativeBorderBeam tone="blue" pill length={44} />
                  </If>
                </Press>
              </If>
            </View>
          </View>

          <If when={!!currentRepo()?.note && !currentRepo()?.problem}>
            <Card class="border-line-soft bg-warn-soft px-3 py-2">
              <Text class="text-(--text-xs) text-warn">{currentRepo()?.note ?? ""}</Text>
            </Card>
          </If>

          {/* Problem / Empty / Pipeline Rail */}
          <If
            when={currentRepo()}
            else={
              <Card class="items-center justify-center gap-3 p-6 min-h-[160px]" testID="factory-empty">
                <Text class="text-center text-(--text-13) text-muted-foreground">
                  {hasAction("refresh") && !hasAction("track")
                    ? "Loading factory boards…"
                    : state()?.at
                      ? `No factory run folders under ${state()?.root || "~/.factory"}. A build, review or ship run makes them.`
                      : "No board yet."}
                </Text>
                <If when={can("track")}>
                  <View class="flex-row flex-wrap items-center justify-center gap-2 max-w-[440px] w-full">
                    <If when={!!untrackedWorkspace()}>
                      <Button
                        label={`Track ${untrackedWorkspace()}`}
                        disabled={hasAction("track")}
                        testID="factory-track-workspace-empty"
                        onPress={() => submitTrackRepo(untrackedWorkspace())}
                      />
                    </If>
                    <View class="flex-row items-center gap-2 flex-1 min-w-[220px]">
                      <Input
                        class="min-w-0 flex-1"
                        value={trackDraft()}
                        placeholder="owner/repo"
                        maxLength={120}
                        readonly={hasAction("track")}
                        testID="factory-empty-track-input"
                        onChange={({ value }) => trackDraft.set(value)}
                        onSubmit={() => submitTrackRepo()}
                        submitBehavior="submit"
                      />
                      <Button
                        label={hasAction("track") ? "…" : "Track"}
                        variant={untrackedWorkspace() ? "outlined" : "primary"}
                        disabled={!REPO_RE.test(trackDraft().trim()) || hasAction("track")}
                        testID="factory-empty-track-submit"
                        onPress={() => submitTrackRepo()}
                      />
                    </View>
                  </View>
                </If>
              </Card>
            }
          >
            {(repo) => (
              <If
                when={!repo().problem}
                else={
                  <Card class="border-line-soft bg-close px-3.5 py-3" testID="factory-problem">
                    <Text class="text-(--text-13) text-danger">{repo().problem ?? ""}</Text>
                  </Card>
                }
              >
                <If
                  when={!needsV2Upgrade(state())}
                  else={
                    <Card class="items-center justify-center p-6">
                      <Text class="text-(--text-13) text-muted-foreground">Upgrading board state…</Text>
                    </Card>
                  }
                >
                  <View class="gap-1 pt-1" testID="factory-pipeline">
                    {/* Sent-back loop arch above New stage in wide layout */}
                    <If when={wideLayout() && (repo().sent_back ?? 0) > 0}>
                      <View class="flex-row">
                        <View class="flex-1 pr-4" />
                        <View class="flex-1 pr-4">
                          <View class="ml-[4px] h-5 rounded-t-[8px] border border-b-0 border-dashed border-line items-center justify-start">
                            <View class="-mt-2 bg-card px-2">
                              <Text class="font-mono text-(--text-11) text-placeholder">
                                {`${repo().sent_back} sent back`}
                              </Text>
                            </View>
                          </View>
                        </View>
                        <View class="flex-1 pr-4" />
                        <View class="flex-1 pr-4" />
                        <View class="flex-1" />
                      </View>
                    </If>

                    <View class={wideLayout() ? "flex-row items-start" : "gap-1"}>
                      <If
                        when={wideLayout()}
                        else={
                          <View class="gap-1">
                            {/* In narrow/sidebar layout, park Backlog at the bottom so active stages come first */}
                            <Each
                              of={[STAGES[1], STAGES[2], STAGES[3], STAGES[4], STAGES[0]]}
                              key={(s) => s.key}
                            >
                              {(st, idx) => renderStageColumn(repo(), st(), idx())}
                            </Each>
                          </View>
                        }
                      >
                        <Each of={STAGES} key={(s) => s.key}>
                          {(st, idx) => renderStageColumn(repo(), st(), idx())}
                        </Each>
                      </If>
                    </View>
                  </View>
                </If>
              </If>
            )}
          </If>
        </If>
      </Scroll>

      {/* OUT-OF-FLOW ITEM THREAD DETAIL DRAWER */}
      <View class="absolute left-0 top-0 size-0" style={{ pointerEvents: "box-none" }}>
        <Dialog
          open={Boolean(openedDetail())}
          animation="fade"
          closeOnEscape
          closeOnBackdropPress
          accessibilityLabel={openedDetail()?.item.title ?? "Item thread"}
          testID="factory-detail-dialog"
          backdropClass="bg-scrim"
          class="flex-1 flex-row justify-end"
          onOpenChange={({ open }) => {
            if (!open) closeItemDrawer();
          }}
        >
          <If when={openedDetail()}>
            {(detail) => {
              const item = () => detail().item;
              const repo = () => detail().repo;
              const moveTok = () => detail().moveToken;
              const liveInfo = () => liveRunsOf(repo()).byItem.get(item().label);
              const hasToc = () => (item().sections?.length ?? 0) >= TOC_MIN_SECTIONS;
              const ownersSet = () => new Set(repo().owners ?? []);
              const moveDisabled = () =>
                hasAction("move", repo().repo) || (hasExclusive() && !hasAction("move", repo().repo));

              return (
                <View
                  class={`h-full bg-dialog border-l border-line-soft ${
                    hasToc() && wideLayout() ? "w-[860px] max-w-full" : "w-[660px] max-w-full"
                  }`}
                >
                  {/* Drawer Sticky Bar */}
                  <View class="flex-row items-center justify-between gap-2 min-h-[46px] px-4 border-b border-line-soft bg-dialog">
                    <View class="flex-row items-center gap-2 min-w-0 flex-1">
                      <Press
                        accessibilityLabel={`Copy ${item().label}`}
                        onPress={() => copyId(item().label)}
                        class="px-1.5 py-0.5 -ml-1.5 rounded-[4px] hover:bg-hover"
                      >
                        <Text
                          class={`font-mono text-(--text-xs) font-medium ${
                            copiedId() === item().label ? "text-ok" : "text-muted-foreground"
                          }`}
                        >
                          {copiedId() === item().label ? `✓ ${item().label}` : item().label}
                        </Text>
                      </Press>
                      <Text class="font-mono text-(--text-xs) text-placeholder">·</Text>
                      <Text class="font-mono text-(--text-xs) text-muted-foreground">{item().folder}</Text>
                      <If when={liveInfo()}>
                        {(info) => (
                          <LiveDot
                            info={info()}
                            canOpen={canOpenSession()}
                            tip={liveTipText(
                              info(),
                              `${RUN_ING[info().run]} now`,
                              Boolean(info().session && canOpenSession()),
                            )}
                            onOpen={openSession}
                          />
                        )}
                      </If>
                    </View>

                    <View class="flex-row items-center gap-1.5">
                      <If when={item().folder === "backlog" && can("move") && !!moveTok()}>
                        <Press
                          disabled={moveDisabled()}
                          testID="factory-drawer-move-new"
                          onPress={() => ask("move", { repo: repo().repo, to: "new", items: [moveTok()] })}
                          class="min-h-7 px-3 py-1 rounded-full border border-blue bg-selection hover:bg-outline-bg-hover items-center justify-center disabled:opacity-45"
                        >
                          <Text class="text-(--text-xs) font-medium text-blue">To new</Text>
                        </Press>
                        <Press
                          disabled={moveDisabled()}
                          testID="factory-drawer-move-stop"
                          onPress={() => ask("move", { repo: repo().repo, to: "stop", items: [moveTok()] })}
                          class="min-h-7 px-3 py-1 rounded-full border border-line bg-outline-bg hover:bg-outline-bg-hover items-center justify-center disabled:opacity-45"
                        >
                          <Text class="text-(--text-xs) font-medium text-subtle">Stop</Text>
                        </Press>
                      </If>
                      <Press
                        accessibilityLabel="Close (Esc)"
                        testID="factory-drawer-close"
                        onPress={closeItemDrawer}
                        class="size-7 rounded-full hover:bg-hover items-center justify-center"
                      >
                        <Text class="text-(--text-sm) text-muted-foreground">✕</Text>
                      </Press>
                    </View>
                  </View>

                  <View class={`flex-1 min-h-0 ${hasToc() && wideLayout() ? "flex-row" : ""}`}>
                    {/* Section Index TOC (Wide layout rail or compact top strip) */}
                    <If when={hasToc()}>
                      <Scroll
                        horizontal={!wideLayout()}
                        scrollbar={false}
                        class={
                          wideLayout()
                            ? "w-[204px] border-r border-line-faint p-3.5"
                            : "max-h-10 border-b border-line-soft px-3 py-1.5"
                        }
                      >
                        <View class={wideLayout() ? "gap-1" : "flex-row items-center gap-1.5"}>
                          <Each of={item().sections} key={(_, i) => `toc-${i}`}>
                            {(sec, idx) => {
                              const verdictMatch = () =>
                                sec().kind === "review" ? /^verdict:\s*(pass|fix)\b/im.exec(sec().body) : null;
                              const label = () => {
                                if (sec().kind === "review") {
                                  const v = verdictMatch()?.[1]?.toLowerCase();
                                  return v ? `Review · ${v}` : "Review";
                                }
                                if (sec().kind === "plan" || sec().kind === "question") {
                                  return sec().kind[0].toUpperCase() + sec().kind.slice(1);
                                }
                                return sectionGist(sec().body) || sec().who;
                              };
                              const dotClass = () => {
                                if (sec().kind === "review") {
                                  const v = verdictMatch()?.[1]?.toLowerCase();
                                  if (v === "pass") return "bg-ok rounded-[1px]";
                                  if (v === "fix") return "bg-danger rounded-[1px]";
                                  return "bg-muted-foreground rounded-[1px]";
                                }
                                if (sec().kind === "question") return "bg-warn rounded-full";
                                if (sec().kind === "plan") return "bg-muted-foreground rounded-[1.5px]";
                                if (ownersSet().has(sec().who)) return "bg-foreground rounded-full";
                                if (sec().who === "factory") return "bg-line rounded-full";
                                return "border border-muted-foreground bg-transparent rounded-full";
                              };
                              const isCurrent = () => activeTocIndex() === idx();

                              return (
                                <Press
                                  accessibilityLabel={`${sec().who} · ${sec().time}: ${label()}`}
                                  onPress={() => jumpToSection(idx())}
                                  class={`flex-row items-center gap-2 px-2 py-1 rounded-(--radius-control) ${
                                    isCurrent() ? "bg-selection" : "hover:bg-hover"
                                  }`}
                                >
                                  <View class={`size-1.5 ${dotClass()}`} />
                                  <Text
                                    class={`min-w-0 flex-1 truncate text-(--text-xs) ${
                                      isCurrent()
                                        ? "font-medium text-foreground"
                                        : ownersSet().has(sec().who)
                                          ? "text-subtle"
                                          : "text-muted-foreground"
                                    }`}
                                  >
                                    {wideLayout() ? label() : `${idx() + 1}. ${sec().kind || sec().who}`}
                                  </Text>
                                </Press>
                              );
                            }}
                          </Each>
                        </View>
                      </Scroll>
                    </If>

                    {/* Drawer Main Thread Content */}
                    <Scroll
                      ref={(r) => {
                        drawerScroll = r;
                      }}
                      class="flex-1"
                      contentClass="p-5 pb-10 gap-3"
                    >
                      <Text class="text-(--text-lg) font-semibold text-foreground select-text">
                        {item().title}
                      </Text>

                      <If when={item().turn === "you" && !!item().ask}>
                        <Text class="text-(--text-13) font-medium text-warn">
                          {`${item().ask}. Waiting ${item().age}.`}
                        </Text>
                      </If>

                      <If when={item().problems?.length > 0}>
                        <Text class="text-(--text-xs) text-danger">
                          {`The file breaks the format: ${item().problems.join("; ")}.`}
                        </Text>
                      </If>

                      {/* Folder Stay Trail */}
                      <If when={item().steps?.length > 0}>
                        <View class="flex-row flex-wrap items-center gap-1.5 pt-0.5">
                          <Each of={item().steps} key={(_, i) => `step-${i}`}>
                            {(step, idx) => {
                              const isLast = () => idx() === item().steps.length - 1;
                              return (
                                <View class="flex-row items-center gap-1.5">
                                  <Text
                                    class={`font-mono text-(--text-11-5) ${
                                      isLast() ? "font-semibold text-foreground" : "text-muted-foreground"
                                    }`}
                                  >
                                    {step()[0]}
                                  </Text>
                                  <If when={!!step()[1]}>
                                    <Text class="font-mono text-(--text-11-5) text-placeholder">{step()[1]}</Text>
                                  </If>
                                  <If when={!isLast()}>
                                    <Text class="font-mono text-(--text-11-5) text-line">→</Text>
                                  </If>
                                </View>
                              );
                            }}
                          </Each>
                        </View>
                      </If>

                      {/* Branch & Compare Fact */}
                      <If when={!!item().branch}>
                        <View selectable class="gap-0.5">
                          <Text class="font-mono text-(--text-11-5) text-muted-foreground select-text">
                            {item().branch}
                          </Text>
                          <If when={!!item().link}>
                            <Text class="font-mono text-(--text-11) text-placeholder select-text">
                              {item().link}
                            </Text>
                          </If>
                        </View>
                      </If>

                      {/* Chronological Thread Messages */}
                      <View class="border-t border-line-soft pt-1 mt-1 gap-0">
                        <Each of={item().sections} key={(_, i) => `sec-${i}`}>
                          {(sec, idx) => {
                            const kindBadge = () =>
                              sec().kind === "plan"
                                ? "Plan"
                                : sec().kind === "review"
                                  ? "Review"
                                  : sec().kind === "question"
                                    ? "Question"
                                    : "";
                            return (
                              <View
                                onLayout={({ bounds }) => {
                                  sectionOffsets.set(idx(), bounds.origin.y);
                                }}
                                class={`py-3.5 gap-2 ${idx() ? "border-t border-line-faint" : ""}`}
                              >
                                <View class="flex-row flex-wrap items-center justify-between gap-2">
                                  <View class="flex-row items-center gap-2">
                                    <Text class="text-(--text-13) font-semibold text-foreground">{sec().who}</Text>
                                    <If when={!!kindBadge()}>
                                      <View class="min-h-[18px] px-2 py-0.5 rounded-full bg-muted items-center justify-center">
                                        <Text class="font-mono text-(--text-10-5) font-medium text-muted-foreground">
                                          {kindBadge()}
                                        </Text>
                                      </View>
                                    </If>
                                  </View>
                                  <Text class="font-mono text-(--text-11-5) text-placeholder">{sec().time}</Text>
                                </View>

                                {renderSectionBody(sec())}
                              </View>
                            );
                          }}
                        </Each>

                        <If when={Boolean(item().trimmed)}>
                          <Card class="border-line-soft bg-muted p-3 mt-2">
                            <Text class="text-(--text-xs) text-muted-foreground select-text">
                              {repo().github_url
                                ? `Thread omitted to fit state budget. File: ${repo().github_url}/blob/factory_board/${item().file}`
                                : `Thread omitted to fit state budget (${item().file}).`}
                            </Text>
                          </Card>
                        </If>
                      </View>
                    </Scroll>
                  </View>
                </View>
              );
            }}
          </If>
        </Dialog>
      </View>
    </View>
  );
}

mount(FactoryWorkbench);
