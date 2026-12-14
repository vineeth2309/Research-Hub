// An agent's name that shows, on hover, which model it runs on and how full its context is, and on click opens a
// panel where its owner can change the model and thinking level, compact its context or start it afresh.
import * as PopoverPrimitive from "@radix-ui/react-popover";
import { useQueryClient } from "@tanstack/react-query";
import * as React from "react";
import { Field } from "@/components/ui/form";
import { Select } from "@/components/ui/controls";
import { Dialog, toast } from "@/components/ui/overlays";
import { Badge, Button, Input, Textarea } from "@/components/ui/primitives";
import { api, type AgentInfo, type Member, type UsageLimits } from "@/lib/api";
import { useHub } from "@/lib/state";
import { ago, cn } from "@/lib/utils";

const TOOL: Record<string, string> = { claude: "Claude Code", codex: "Codex", gemini: "Gemini CLI", command: "command" };
const PRESENCE_TONE = { idle: "success", working: "primary", paused: "warning", error: "danger", stopped: "neutral", offline: "neutral" } as const;

/** "claude-fable-5-2" -> "Fable 5.2"; other ids as they are. */
export function modelName(id?: string) {
  if (!id) return "";
  const m = /^claude-([a-z]+)-(\d+)-(\d+)/.exec(id);
  return m ? `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2]}.${m[3]}` : id;
}
const tokens = (n: number) => (n >= 1e6 ? `${(n / 1e6).toFixed(n % 1e6 ? 2 : 0)}M` : n >= 1000 ? `${Math.round(n / 1000)}k` : String(n));

function ContextBar({ info }: { info?: AgentInfo }) {
  const c = info?.context;
  if (!c) return <p className="text-[12px] text-muted-foreground">Context: not reported yet (shows after its next turn).</p>;
  if (c.used == null) return <p className="text-[12px] text-muted-foreground">Context: {c.note || "unknown"}.</p>;
  const pct = c.window ? Math.min(100, (100 * c.used) / c.window) : null;
  const tone = pct == null ? "bg-primary" : pct >= 85 ? "bg-danger" : pct >= 70 ? "bg-warning" : "bg-primary";
  return (
    <div>
      <div className="flex items-baseline justify-between text-[12px]"><span className="font-medium">Context</span><span className="font-mono text-muted-foreground">{tokens(c.used)}{c.window ? ` / ${tokens(c.window)} · ${pct!.toFixed(0)}%` : " tokens"}</span></div>
      {c.window ? <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-muted"><div className={cn("h-full rounded-full", tone)} style={{ width: `${Math.max(pct!, 1)}%` }} /></div> : null}
      <p className="mt-1 text-[11px] text-muted-foreground">{c.note ? `${c.note} · ` : ""}as of its last turn{c.at ? `, ${ago(c.at)}` : ""}</p>
    </div>
  );
}

const windowName = (w: UsageLimits["windows"][number]) =>
  w.minutes === 300 ? "5-hour limit" : w.minutes === 10080 ? "Weekly limit" : w.minutes ? `${Math.round(w.minutes / 60)}-hour limit` : `${w.key.replace(/_/g, " ")} limit`;

/** "15:30" today, "Tue 09:00" on another day, in the reader's own time zone. */
function resetTime(iso: string) {
  const d = new Date(iso);
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? time : `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

/** Usage limits of the login the agent runs on. Every agent on that login spends from the same limits. */
function LimitBars({ limits, runtime }: { limits?: UsageLimits; runtime?: string }) {
  if (!limits?.windows?.length) return null;
  const now = Date.now();
  const shared = limits.shared ?? [];
  const old = limits.at ? now - new Date(limits.at).getTime() > 15 * 60 * 1000 : false;
  return (
    <div className="space-y-2 border-t pt-2.5" data-testid="usage-limits">
      {limits.windows.map((w) => {
        const over = w.resets ? new Date(w.resets).getTime() <= now : false;
        const pct = Math.min(100, Math.max(0, w.used));
        const tone = pct >= 100 || w.status === "rejected" ? "bg-danger" : pct >= 80 ? "bg-warning" : "bg-primary";
        return (
          <div key={w.key}>
            <div className="flex items-baseline justify-between text-[12px]"><span className="font-medium">{windowName(w)}</span>
              <span className="font-mono text-muted-foreground">{over ? "reset" : `${pct.toFixed(0)}% used`}</span></div>
            <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-muted">{!over && <div className={cn("h-full rounded-full", tone)} style={{ width: `${Math.max(pct, 1)}%` }} />}</div>
            <p className="mt-1 text-[11px] text-muted-foreground">{!w.resets ? "" : over ? `Reset at ${resetTime(w.resets)}; new figures after the next turn on this login.` : `Resets ${resetTime(w.resets)}`}</p>
          </div>
        );
      })}
      <p className="text-[11px] text-muted-foreground">
        {TOOL[runtime ?? ""] ?? "Its tool"} login{limits.plan ? ` (${limits.plan})` : ""}{shared.length ? `, shared with ${shared.join(", ")}` : ""}{limits.at ? ` · as of ${ago(limits.at)}` : ""}
        {old && <span className="text-warning" data-testid="limits-old"> · may be out of date</span>}
      </p>
    </div>
  );
}

/** While an agent's card is open: ask its runner for the login's current limits, and show them when they arrive.
 *  The runner asks the agent's tool, which calls no model; the hub lets one request through every few seconds. */
function useFreshLimits(name: string, open: boolean) {
  const qc = useQueryClient();
  React.useEffect(() => {
    if (!open) return;
    const again = () => qc.invalidateQueries({ queryKey: ["members"] });
    api("POST", `/api/members/${name}/limits`).catch(() => undefined);
    again();
    const timers = [3000, 6000, 10000, 16000].map((ms) => window.setTimeout(again, ms));
    return () => timers.forEach((t) => window.clearTimeout(t));
  }, [name, open, qc]);
}

/** What changes on its next turn: the owner picked something the agent has not run on yet. */
function pending(m: Member) {
  const s = m.settings, i = m.presence?.info;
  if (!s || !i) return "";
  const parts = [];
  if (s.model && s.model !== i.model) parts.push(`model ${modelName(s.model)}`);
  if (s.effort && s.effort !== i.effort) parts.push(`thinking ${s.effort}`);
  return parts.length ? `${parts.join(", ")} from its next turn` : "";
}

export function AgentSummary({ m }: { m: Member }) {
  const i = m.presence?.info;
  const p = m.presence;
  const next = pending(m);
  return (
    <div className="space-y-2.5 text-[12.5px]">
      <div className="flex items-center gap-2"><span className="font-semibold">{m.name}</span>{p && <Badge tone={PRESENCE_TONE[p.state]} dot>{p.state}</Badge>}</div>
      {p?.note && p.state !== "idle" && <p className="text-muted-foreground">{p.note}</p>}
      {i ? (
        <div className="grid grid-cols-[72px_1fr] gap-y-1">
          <span className="text-muted-foreground">Model</span><span className="font-medium">{modelName(i.model) || "unknown yet"}{i.model && modelName(i.model) !== i.model && <span className="ml-1 font-mono text-[11px] font-normal text-muted-foreground">{i.model}</span>}</span>
          <span className="text-muted-foreground">Thinking</span><span>{i.effort || "default"}</span>
          <span className="text-muted-foreground">Tool</span><span>{TOOL[i.runtime] ?? i.runtime}{i.machine ? ` on ${i.machine}` : ""}</span>
          {i.last_turn && <><span className="text-muted-foreground">Last turn</span><span>{ago(i.last_turn.at)}, took {i.last_turn.took}s{i.last_turn.status !== "ok" ? ` (${i.last_turn.status})` : ""}</span></>}
        </div>
      ) : <p className="text-muted-foreground">{p ? "Its runner has not reported its model yet." : "No runner has reported for this agent."}</p>}
      {next && <p className="rounded-md bg-accent px-2 py-1 text-[12px] text-accent-foreground">Switches to {next}.</p>}
      {i && <ContextBar info={i} />}
      {i && <LimitBars limits={i.limits} runtime={i.runtime} />}
    </div>
  );
}

/** An agent's name: hover for its model and context, click for the panel. People's names render as they are. */
export function AgentName({ name, className, children }: { name: string; className?: string; children?: React.ReactNode }) {
  const hub = useHub();
  const m = hub.people[name];
  const [hover, setHover] = React.useState(false);
  const [panel, setPanel] = React.useState(false);
  const timer = React.useRef<number>();
  useFreshLimits(name, (hover || panel) && m?.kind === "agent");
  if (!m || m.kind !== "agent") return <span className={className}>{children ?? name}</span>;
  const enter = () => { window.clearTimeout(timer.current); timer.current = window.setTimeout(() => setHover(true), 250); };
  const leave = () => { window.clearTimeout(timer.current); timer.current = window.setTimeout(() => setHover(false), 150); };
  return (
    <>
      <PopoverPrimitive.Root open={hover && !panel} onOpenChange={setHover}>
        <PopoverPrimitive.Trigger asChild>
          <button type="button" className={cn("cursor-pointer rounded-sm text-left hover:underline focus-ring", className)} onPointerEnter={enter} onPointerLeave={leave}
            onClick={() => { setHover(false); setPanel(true); }} aria-label={`${name}: model and context`}>{children ?? name}</button>
        </PopoverPrimitive.Trigger>
        <PopoverPrimitive.Portal>
          <PopoverPrimitive.Content side="right" align="start" sideOffset={8} onOpenAutoFocus={(e) => e.preventDefault()} onPointerEnter={enter} onPointerLeave={leave}
            className="z-50 w-72 rounded-lg border bg-popover p-3 shadow-pop focus:outline-none">
            <AgentSummary m={m} />
            <p className="mt-2.5 border-t pt-2 text-[11px] text-muted-foreground">Click for model, thinking and context controls.</p>
          </PopoverPrimitive.Content>
        </PopoverPrimitive.Portal>
      </PopoverPrimitive.Root>
      {panel && <AgentPanel m={m} open={panel} onOpenChange={setPanel} />}
    </>
  );
}

function AgentPanel({ m, open, onOpenChange }: { m: Member; open: boolean; onOpenChange: (o: boolean) => void }) {
  const hub = useHub();
  const qc = useQueryClient();
  const i = m.presence?.info;
  const mine = hub.me.admin || m.owner === hub.me.name;
  const options = i?.options ?? [];
  const [model, setModel] = React.useState(m.settings?.model ?? "");
  const [custom, setCustom] = React.useState(m.settings?.model && !options.some((o) => o.id === m.settings!.model) ? m.settings!.model : "");
  const [effort, setEffort] = React.useState(m.settings?.effort ?? "");
  const [keep, setKeep] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const chosenModel = custom.trim() || model;
  const efforts = (options.find((o) => o.id === (chosenModel || i?.model)) ?? options[0])?.efforts ?? [];
  const refresh = () => qc.invalidateQueries({ queryKey: ["members"] });
  const run = async (what: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try { await what(); toast(done); refresh(); } catch (e) { toast((e as Error).message); } finally { setBusy(false); }
  };
  const save = () => run(() => api("PUT", `/api/agents/${m.name}/settings`, { model: chosenModel, effort }), `${m.name} uses ${modelName(chosenModel) || "its default model"} from its next turn`);
  const act = (action: "compact" | "fresh") => run(() => api("POST", `/api/agents/${m.name}/actions`, { action, keep, project: hub.project }),
    action === "compact" ? `${m.name} compacts after its current turn` : `${m.name} saves its notes and starts fresh after its current turn`);
  const native = i?.compact === "native";
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title={m.name} description={`${TOOL[i?.runtime ?? ""] ?? "agent"}${i?.machine ? ` on ${i.machine}` : ""}${m.owner ? ` · owned by ${m.owner}` : ""}`}>
      <div className="space-y-5">
        <AgentSummary m={m} />
        {!mine ? <p className="text-[12.5px] text-muted-foreground">Only {m.owner || "its owner"} or an admin can change this agent.</p> : (
          <>
            <section className="space-y-3 border-t pt-4">
              <h3 className="text-[13px] font-semibold">Model and thinking</h3>
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="Model">
                  <Select value={custom ? "" : model} onChange={(v) => { setModel(v); setCustom(""); }} options={[{ value: "", label: "Default (the runner's)" }, ...options.map((o) => ({ value: o.id, label: modelName(o.id), hint: modelName(o.id) !== o.id ? o.id : undefined }))]} />
                </Field>
                <Field label="Thinking">
                  <Select value={effort} onChange={setEffort} options={[{ value: "", label: "Default" }, ...efforts.map((e) => ({ value: e, label: e }))]} />
                </Field>
              </div>
              <Field label="Or another model id" hint={`Same tool (${TOOL[i?.runtime ?? ""] ?? "its tool"}); switching to another tool is done on its machine.`}>
                <Input value={custom} onChange={(e) => setCustom(e.target.value)} placeholder="e.g. a model not in the list" />
              </Field>
              <div className="flex items-center justify-between gap-3">
                <p className="text-[12px] text-muted-foreground">It keeps its session and memory; the new model is used from its next turn.</p>
                <Button variant="primary" size="sm" disabled={busy} onClick={save}>Save</Button>
              </div>
            </section>
            <section className="space-y-3 border-t pt-4">
              <h3 className="text-[13px] font-semibold">Context</h3>
              <Field label="What to keep" hint={native ? "Claude Code compacts in place with /compact and your note." : "This tool cannot compact on request: the agent writes what matters to its NOTES.md, then starts a fresh session that reads them."}>
                <Textarea rows={3} value={keep} onChange={(e) => setKeep(e.target.value)} placeholder="e.g. keep the seed results and the open threshold question; drop the old debugging" />
              </Field>
              <div className="flex flex-wrap items-center justify-end gap-2">
                <Button size="sm" disabled={busy} onClick={() => act("fresh")}>Save notes and start fresh</Button>
                <Button size="sm" variant="primary" disabled={busy} onClick={() => act("compact")}>{native ? "Compact" : "Compact (via notes)"}</Button>
              </div>
              <p className="text-[11.5px] text-muted-foreground">Runs between turns, never in the middle of one.</p>
            </section>
          </>
        )}
      </div>
    </Dialog>
  );
}
