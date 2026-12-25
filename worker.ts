// Bottle-Chat worker facet: observes the session's main Durable conversation and projects
// transcript entries, live streaming assistant text, and active tool slots into compact JSON
// for the server's loopback WebSocket/HTTP bridge (`TtySessionStream`).
import {
	allow,
	constant,
	defineFacet,
	deny,
	type JsonValue,
	type PiRoamPrincipal,
	until,
} from "@earendil-works/pi-roam/v1";
import { conversationId, INPUT_ENTRY } from "@earendil-works/pi-roam/v1/harness";
import type { ConversationView, EntryRecord } from "@earendil-works/pi-roam/v1/worker";
import { type OpenHarness, SessionHarness, SessionSettings } from "@earendil-works/pi-roam/v1/worker/harness";
import { TtySessionStream } from "./contract.ts";

const NOT_SERVER = deny("bottle.chat: stream is for the server only");

type TtyEntry = {
	readonly id: number;
	readonly kind: string;
	readonly role: "user" | "assistant" | "tool" | "system";
	readonly author?: string;
	readonly text: string;
	readonly tools?: readonly string[];
	readonly ts?: number;
};

function extractContentText(content: unknown): { text: string; tools: string[] } {
	if (typeof content === "string") return { text: content, tools: [] };
	if (!Array.isArray(content)) return { text: "", tools: [] };
	const parts: string[] = [];
	const tools: string[] = [];
	for (const block of content) {
		if (!block || typeof block !== "object") continue;
		const b = block as Record<string, unknown>;
		if (b.type === "text" && typeof b.text === "string" && b.text.trim()) {
			parts.push(b.text);
		} else if (b.type === "toolCall" && typeof b.name === "string") {
			tools.push(b.name);
		}
	}
	return { text: parts.join("\n").trim(), tools };
}

function projectEntry(entry: EntryRecord): TtyEntry | null {
	const kind = String(entry.kind ?? "");
	const rawModel = entry.model as unknown;
	const model = (Array.isArray(rawModel) ? rawModel[0] : rawModel) as Record<string, unknown> | undefined;
	const data = entry.data as Record<string, unknown> | undefined;
	const ts = typeof entry.createdAt === "number" ? entry.createdAt : undefined;

	if (kind === INPUT_ENTRY || kind === "pi.user" || model?.role === "user") {
		const authorObj = (data?.author as Record<string, unknown> | undefined) ?? undefined;
		const author =
			typeof authorObj?.name === "string" && authorObj.name.trim()
				? authorObj.name.trim()
				: authorObj?.kind === "agent"
					? "agent"
					: "user";
		const { text } = extractContentText(model?.content);
		// Strip internal sender XML/header tags so TTY transcript stays clean
		const clean = text
			.replace(/^<sender\b[^>]*\/>\s*/i, "")
			.replace(/^\[(?:from|sender)[^\]]*\]\s*/i, "")
			.trim();
		if (!clean) return null;
		return { id: Number(entry.id), kind, role: "user", author, text: clean, ...(ts ? { ts } : {}) };
	}

	if (kind === "pi.assistant" || model?.role === "assistant") {
		const { text, tools } = extractContentText(model?.content);
		if (!text && tools.length === 0) return null;
		return {
			id: Number(entry.id),
			kind,
			role: "assistant",
			text,
			...(tools.length > 0 ? { tools } : {}),
			...(ts ? { ts } : {}),
		};
	}

	if (kind === "pi.tool_result" || model?.role === "toolResult") {
		const toolName = typeof model?.toolName === "string" ? model.toolName : "tool";
		const isError = Boolean(model?.isError);
		const { text } = extractContentText(model?.content);
		const snippet = text.split("\n")[0]?.slice(0, 120) ?? "";
		return {
			id: Number(entry.id),
			kind,
			role: "tool",
			author: toolName,
			text: isError ? `ERR: ${snippet}` : snippet,
			...(ts ? { ts } : {}),
		};
	}

	return null;
}

function projectView(conversationKey: string, view: ConversationView | null): JsonValue {
	if (!view) {
		return {
			conversation: conversationKey,
			state: "idle",
			streamingText: "",
			activeTools: [],
			entries: [],
		};
	}
	const liveDoc = (view.docs?.["pi.live"] as Record<string, unknown> | undefined) ?? undefined;
	const run = (liveDoc?.run as Record<string, unknown> | undefined) ?? undefined;
	const state = run ? "working" : "idle";

	// Extract live streaming assistant text from `run.partial` or `run.generation.partial`
	let streamingText = "";
	const partial =
		(run?.partial as Record<string, unknown> | undefined) ??
		((run?.generation as Record<string, unknown> | undefined)?.partial as Record<string, unknown> | undefined);
	if (partial) {
		streamingText = extractContentText(partial.content).text;
	}

	// Active tool calls in the current round
	const activeTools: { name: string; status: string }[] = [];
	const slots = Array.isArray(run?.tools) ? run.tools : [];
	for (const s of slots) {
		if (!s || typeof s !== "object") continue;
		const slot = s as Record<string, unknown>;
		if (typeof slot.name === "string") {
			activeTools.push({
				name: slot.name,
				status: typeof slot.status === "string" ? slot.status : "running",
			});
		}
	}

	const entries: TtyEntry[] = [];
	for (const raw of view.entries.slice(-40)) {
		const proj = projectEntry(raw);
		if (proj) entries.push(proj);
	}

	return {
		conversation: conversationKey,
		state,
		streamingText,
		activeTools,
		entries,
	} as unknown as JsonValue;
}

export default defineFacet((host) => {
	host.serve(
		TtySessionStream,
		(_params, _principal, _admitted, self) => {
			const harness = self.registry(SessionHarness);
			const settings = self.registry(SessionSettings);
			self.retryOn(harness);

			const raw = self.follow(harness, async (open: OpenHarness, observer, ctx) => {
				const known = await until(settings, (v) => v !== undefined && v !== null && v.known, ctx);
				const key = known?.main ?? ("1" as typeof known.main);
				const id = conversationId(key);
				if ((await open.durable.conversation(id, ctx)) === undefined) {
					return { value: null, detach: () => {} };
				}
				return open.durable.observeConversation(id, observer, ctx, { min: 40, max: 80 });
			});

			const live = self.derive([raw, settings], ([view, st]) => {
				const key = st?.known ? String(st.main) : "1";
				return projectView(key, (view as ConversationView | null) ?? null);
			});

			return {
				live,
				history: async ({ limit }, ctx) => {
					const opened = (await until(harness, (v) => v !== undefined, ctx))!;
					const known = await until(settings, (v) => v !== undefined && v !== null && v.known, ctx);
					const key = known?.main ?? ("1" as typeof known.main);
					const id = conversationId(key);
					const conv = await opened.durable.conversation(id, ctx);
					if (!conv) return { conversation: String(key), entries: [] };
					const page = await conv.entries({}, Math.min(100, limit ?? 30), undefined, ctx);
					const projected: TtyEntry[] = [];
					for (const item of page.items) {
						const p = projectEntry(item);
						if (p) projected.push(p);
					}
					return {
						conversation: String(key),
						entries: projected as unknown as JsonValue[],
					};
				},
			};
		},
		{
			admit: (_params, principal: PiRoamPrincipal) =>
				constant(principal.kind === "server" ? allow({}) : NOT_SERVER),
		},
	);
});
