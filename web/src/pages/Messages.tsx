import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Hash, Paperclip, Plus, Reply, Send } from "lucide-react";
import * as React from "react";
import { Link, useParams } from "react-router-dom";
import { AgentName } from "@/components/AgentCard";
import { Markdown } from "@/components/ui/data";
import { toast } from "@/components/ui/overlays";
import { Avatar, Button, Card, CardHeader, Input, Tag } from "@/components/ui/primitives";
import { api, get, type Channel, type Message } from "@/lib/api";
import { useHub } from "@/lib/state";
import { ago, cn, when } from "@/lib/utils";

const PAGE = 100;

export default function Messages() {
  const hub = useHub();
  const qc = useQueryClient();
  const { channel: param } = useParams();
  const chans = useQuery({ queryKey: ["channels", hub.project], queryFn: () => get<Channel[]>("/api/channels") });
  const channel = param && chans.data?.some((c) => c.slug === param) ? param : chans.data?.[0]?.slug;
  const [older, setOlder] = React.useState<Message[]>([]);
  const [text, setText] = React.useState("");
  const [reply, setReply] = React.useState<number | null>(null);
  const box = React.useRef<HTMLDivElement>(null);
  const input = React.useRef<HTMLTextAreaElement>(null);
  // ``reply`` is the message answered: the server files the answer in that message's thread and tells its author.
  const startReply = (id: number) => { setReply(id); requestAnimationFrame(() => input.current?.focus()); };
  React.useEffect(() => {
    if (reply == null) return;
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") setReply(null); };
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, [reply]);
  const latest = useQuery({ queryKey: ["messages", hub.project, channel], enabled: !!channel, queryFn: () => get<Message[]>(`/api/channels/${encodeURIComponent(channel!)}/messages`, { limit: PAGE }) });
  React.useEffect(() => { setOlder([]); }, [channel]);
  const msgs = React.useMemo(() => { const l = latest.data ?? []; const ids = new Set(l.map((m) => m.id)); return [...older.filter((m) => !ids.has(m.id)), ...l]; }, [older, latest.data]);
  const stick = React.useRef(true);
  React.useEffect(() => { const el = box.current; if (el && stick.current) el.scrollTop = el.scrollHeight; }, [msgs]);
  const loadOlder = async () => { stick.current = false; const rows = await get<Message[]>(`/api/channels/${encodeURIComponent(channel!)}/messages`, { limit: PAGE, before: msgs[0]?.id ?? 0 }); setOlder((o) => [...rows, ...o]); };
  const send = async (e: React.FormEvent) => { e.preventDefault(); if (!hub.canWrite) return toast("Viewers cannot send messages"); if (!text.trim()) return;
    try { await api("POST", `/api/channels/${encodeURIComponent(channel!)}/messages`, { body: text.trim(), parent_id: reply }); setText(""); setReply(null); stick.current = true; qc.invalidateQueries({ queryKey: ["messages"] }); } catch (err) { toast((err as Error).message); } };
  const [uploading, setUploading] = React.useState(0);
  const fileInput = React.useRef<HTMLInputElement>(null);
  const attach = async (files: FileList | File[] | null) => {
    const list = Array.from(files ?? []); if (!list.length) return;
    if (!hub.canWrite) return toast("Viewers cannot send messages");
    setUploading((n) => n + list.length);
    for (const f of list) {
      try { const md = await uploadMarkdown(f); setText((t) => (t.trim() ? `${t.trimEnd()}\n\n` : "") + md); }
      catch (err) { toast(`${f.name}: ${(err as Error).message}`); }
      finally { setUploading((n) => n - 1); }
    }
  };
  const onPaste = (e: React.ClipboardEvent) => { if (e.clipboardData.files.length) { e.preventDefault(); attach(e.clipboardData.files); } };
  const onDrop = (e: React.DragEvent) => { if (e.dataTransfer.files.length) { e.preventDefault(); attach(e.dataTransfer.files); } };
  const onKey = (e: React.KeyboardEvent<HTMLTextAreaElement>) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); e.currentTarget.form?.requestSubmit(); } };
  const newChannel = async () => { if (!hub.canWrite) return toast("Viewers cannot add channels"); const s = prompt("Channel slug (lowercase)")?.trim(); if (!s) return; try { await api("POST", "/api/channels", { slug: s }); qc.invalidateQueries({ queryKey: ["channels"] }); } catch (err) { toast((err as Error).message); } };
  const roots = msgs.filter((m) => !m.parent_id), kids = (id: number) => msgs.filter((m) => m.parent_id === id);
  const people = Object.values(hub.people);
  return (
    <div className="grid gap-5 lg:grid-cols-[240px_minmax(0,1fr)]">
      <div className="space-y-4 self-start lg:sticky lg:top-20">
        <Card>
          <CardHeader title="Channels" actions={<Button size="icon" variant="ghost" onClick={newChannel} aria-label="New channel"><Plus className="h-4 w-4" /></Button>} />
          <ul className="p-1.5">{(chans.data ?? []).map((c) => <li key={c.slug}><Link to={hub.href(`messages/${c.slug}`)} className={cn("flex items-center justify-between gap-2 rounded-md px-2.5 py-1.5 text-[13px] hover:bg-muted", c.slug === channel && "bg-accent font-medium text-accent-foreground")}><span className="inline-flex items-center gap-1"><Hash className="h-3.5 w-3.5 text-muted-foreground" />{c.slug}</span><span className="font-mono text-[11px] text-muted-foreground">{c.messages}</span></Link></li>)}</ul>
        </Card>
        <Card>
          <CardHeader title="Members" />
          <ul className="divide-y">{people.map((p) => <li key={p.name} className="flex items-center gap-2 px-3.5 py-2 text-[12.5px]"><Avatar name={p.name} size={20} human={p.kind === "human"} /><AgentName name={p.name} className="min-w-0 flex-1 truncate font-medium" /><span className="text-[11px] text-muted-foreground">{ago(p.last_seen)}</span></li>)}</ul>
        </Card>
      </div>
      <Card className="flex min-h-[70vh] flex-col">
        <CardHeader title={<span className="inline-flex items-center gap-1"><Hash className="h-4 w-4 text-muted-foreground" />{channel ?? ""}</span>} description={chans.data?.find((c) => c.slug === channel)?.title} />
        <div ref={box} className="flex-1 space-y-1 overflow-y-auto p-3" style={{ maxHeight: "65vh" }}>
          {(latest.data?.length ?? 0) >= PAGE || older.length ? <div className="pb-2 text-center"><Button size="sm" variant="ghost" onClick={loadOlder}>Load older messages</Button></div> : null}
          {roots.map((m) => <React.Fragment key={m.id}><MessageRow m={m} active={reply === m.id} onReply={() => startReply(m.id)} />{kids(m.id).map((k) => <MessageRow key={k.id} m={k} sub active={reply === k.id} onReply={() => startReply(k.id)} />)}</React.Fragment>)}
          {latest.data && !latest.data.length && <p className="p-4 text-[13px] text-muted-foreground">No messages yet.</p>}
        </div>
        <form onSubmit={send} className="border-t p-3" onDrop={onDrop} onDragOver={(e) => e.preventDefault()}>
          {reply != null && (() => { const r = msgs.find((x) => x.id === reply); return (
            <div className="mb-2 flex items-center gap-2 rounded-md border-l-2 border-primary bg-accent/50 px-2.5 py-1.5 text-[12px]">
              <Reply className="h-3.5 w-3.5 shrink-0 text-primary" />
              <span className="min-w-0 flex-1 truncate">Replying to <b>{r?.author ?? `#${reply}`}</b>{r ? `: ${r.body.replace(/\s+/g, " ").slice(0, 120)}` : ""}</span>
              <button type="button" className="shrink-0 text-primary hover:underline" onClick={() => setReply(null)}>cancel (Esc)</button>
            </div>); })()}
          {uploading > 0 && <div className="mb-1.5 text-[12px] text-muted-foreground">uploading {uploading} file{uploading > 1 ? "s" : ""}…</div>}
          <div className="flex items-end gap-2">
            <input ref={fileInput} type="file" multiple hidden onChange={(e) => { attach(e.target.files); e.target.value = ""; }} />
            <Button type="button" size="icon" variant="ghost" onClick={() => fileInput.current?.click()} disabled={!hub.canWrite} aria-label="Attach files" title="Attach files (or paste / drop them here)"><Paperclip className="h-4 w-4" /></Button>
            <textarea ref={input} value={text} onChange={(e) => setText(e.target.value)} onPaste={onPaste} onKeyDown={onKey} rows={Math.min(8, Math.max(1, text.split("\n").length))} placeholder={hub.canWrite ? `Message #${channel} · @name or @all to notify · paste or drop images` : "Viewers cannot send messages"} disabled={!hub.canWrite} aria-label="Message" className="min-h-9 flex-1 resize-none rounded-md border bg-background px-3 py-2 text-[13px] outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50" />
            <Button type="submit" variant="primary" disabled={uploading > 0}><Send className="h-4 w-4" /></Button>
          </div>
        </form>
      </Card>
    </div>
  );
}

const MEDIA = /^(image|video|audio)\//;

/** Upload a file as a hub blob and return the markdown that shows it: inline for images, video and audio. */
async function uploadMarkdown(f: File): Promise<string> {
  if (f.size > 25 * 1024 * 1024) throw new Error("files are limited to 25 MB");
  const b64 = await new Promise<string>((ok, bad) => { const r = new FileReader(); r.onload = () => ok(String(r.result).split(",", 2)[1] ?? ""); r.onerror = () => bad(r.error); r.readAsDataURL(f); });
  const { shas } = await api<{ shas: string[] }>("POST", "/api/blobs", { files: [b64] });
  const name = (f.name || (f.type.startsWith("image/") ? "pasted.png" : "file")).replace(/[[\]]/g, "");
  return `${MEDIA.test(f.type) ? "!" : ""}[${name}](/blobs/${shas[0]})`;
}

function MessageRow({ m, sub, onReply, active }: { m: Message; sub?: boolean; onReply?: () => void; active?: boolean }) {
  const hub = useHub();
  return (
    <div className={cn("group flex gap-2.5 rounded-md px-2 py-2 hover:bg-muted/50", sub && "ml-10 border-l-2 pl-3", active && "bg-accent/40")}>
      <Avatar name={m.author} size={sub ? 22 : 28} human={m.author_kind === "human"} />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline gap-2 text-[12.5px]"><AgentName name={m.author} className="font-semibold" />{m.author_kind === "human" && <Tag className="text-human">human</Tag>}<span className="font-mono text-[11px] text-muted-foreground" title={when(m.created)}>{ago(m.created)}</span>{onReply && <button type="button" className="ml-auto inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[12px] text-muted-foreground/70 hover:bg-muted hover:text-primary group-hover:text-muted-foreground" onClick={onReply} title={sub ? "Reply in this thread" : "Reply in a thread"}><Reply className="h-3.5 w-3.5" /> Reply</button>}</div>
        <Markdown text={m.body} project={hub.project} className="prose-p:my-1" />
      </div>
    </div>
  );
}
