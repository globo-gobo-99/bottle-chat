// Bottle-Chat server facet: loopback-gated HTTP + WebSocket bridge allowing local terminal clients
// (e.g. inside `rex`) to list Pi Roam sessions, stream live Durable tokens/tools/entries in real time,
// send messages, and stop runs with zero drift from the web browser UI.
import {
	contribute,
	defineFacet,
	idOf,
	PI_WORKSPACE,
	type PluginName,
	SelectionList,
	type SessionId,
	sessionOf,
	ThingsList,
	Workspace,
	type WorkspaceId,
} from "@earendil-works/pi-roam/v1";
import { Project } from "@earendil-works/pi-roam/v1/coding";
import {
	Http,
	type HttpRequest,
	type HttpResponse,
	ServerRuntime,
	serveSelections,
	uuidv7,
	type WebSocketHandle,
} from "@earendil-works/pi-roam/v1/server";
import { AgentKind, SessionControl, SessionPresence, SessionWorkspace } from "@earendil-works/pi-roam/v1/sessions";
import { TtySessionStream } from "./contract.ts";
import { ttyPlugin } from "./plugin.ts";

const LiveSessions = ttyPlugin.selection("live-sessions", {
	kinds: [SessionWorkspace],
	depth: "everything",
	sort: [],
});

const LiveProjects = ttyPlugin.selection("live-projects", {
	kinds: [Project],
	depth: "everything",
	sort: [],
});

const TTY_SCREEN = ttyPlugin.id("sessions-screen");
const PLUGIN_NAME = "bottle.chat" as PluginName;
const BOTTLE_FOCUS_URL = process.env.BOTTLE_BUDDY_FOCUS_URL ?? "http://127.0.0.1:8799/bottle/focus";

let focusedSession: { session: string; updatedAt: number } | null = null;

function notifyBottleFocus(session: string): void {
	void fetch(BOTTLE_FOCUS_URL, {
		method: "POST",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify({ session }),
		signal: AbortSignal.timeout(1000),
	}).catch(() => {});
}

function setFocusedSession(session: string): void {
	focusedSession = { session, updatedAt: Date.now() };
	notifyBottleFocus(session);
}

function isLoopbackAddress(addr: string): boolean {
	return addr === "127.0.0.1" || addr === "::1" || addr === "::ffff:127.0.0.1" || addr.startsWith("127.");
}

function authorizeRequest(request: HttpRequest): boolean {
	const configuredToken = process.env.BOTTLE_CHAT_TOKEN?.trim();
	const authHeader = request.headers.get("authorization") ?? "";
	const queryToken = request.query.get("token")?.trim() ?? "";
	if (configuredToken && (authHeader === `Bearer ${configuredToken}` || queryToken === configuredToken)) {
		return true;
	}
	if (request.headers.get("x-forwarded-for")) return false;
	const remote = request.remoteAddress ?? "";
	return remote !== "" && isLoopbackAddress(remote);
}

type SessionRow = {
	readonly session: string;
	readonly name: string;
	readonly project: string;
	readonly projectId: string | null;
	readonly state: string;
	readonly model: string | null;
	readonly provider: string | null;
	readonly thinking: string | null;
	readonly viewers: number;
	readonly lastActivityAt: number;
};

async function listLiveSessions(
	serverHost: NonNullable<ReturnType<typeof Object>>,
	ctx: Parameters<Parameters<typeof Http>[0] extends never ? never : any>[1],
): Promise<SessionRow[]> {
	const sessions: SessionRow[] = [];
	const host = serverHost as { root: <T>(fn: (root: any) => Promise<T>, ctx: any) => Promise<T> };
	await host.root(async (root) => {
		const projectNames = new Map<string, string>();
		try {
			const projList = await root.get(SelectionList, {
				screen: TTY_SCREEN,
				selection: LiveProjects.name,
				workspace: PI_WORKSPACE,
			});
			const pWatch = await projList.list.watch(ctx);
			pWatch.start(async () => {});
			for (const p of pWatch.value.rows) {
				projectNames.set(String(p.row), String(p.name || String(p.row).slice(0, 8)));
			}
			await pWatch.stop();
		} catch {
			// Fall back cleanly if coding plugin is unavailable
		}

		const listObj = await root.get(SelectionList, {
			screen: TTY_SCREEN,
			selection: LiveSessions.name,
			workspace: PI_WORKSPACE,
		});
		const watched = await listObj.list.watch(ctx);
		watched.start(async () => {});
		try {
			for (const row of watched.value.rows) {
				const session = sessionOf(row.row as WorkspaceId);
				const parentKey = row.parent ? String(row.parent) : "";
				const project = parentKey && projectNames.has(parentKey) ? projectNames.get(parentKey)! : "Global";
				const projectId = parentKey && projectNames.has(parentKey) ? parentKey : null;
				try {
					const things = await root.get(ThingsList, { workspace: session, kind: AgentKind.name, from: "" });
					const tWatch = await things.list.watch(ctx);
					tWatch.start(async () => {});
					const own = tWatch.value.rows.find((r: { from: unknown }) => r.from === null);
					await tWatch.stop();
					if (!own) continue;

					const thing = idOf(AgentKind, own);
					const agent = await root.get(AgentKind.contract, { workspace: session, thing });
					const convWatch = await agent.conversations.watch(ctx);
					convWatch.start(async () => {});
					let viewers = 0;
					try {
						const pres = await root.get(SessionPresence, { session });
						const pWatch = await pres.count.watch(ctx);
						pWatch.start(async () => {});
						viewers = pWatch.value;
						await pWatch.stop();
					} catch {
						viewers = 0;
					}
					const convs = convWatch.value.rows;
					const mainKey = agent.main.value;
					const primary = convs.find((c: { conversation: unknown }) => c.conversation === mainKey) ?? convs[0];
					const runKind = primary?.run?.kind ?? "idle";
					const stepKind = runKind === "busy" ? (primary?.run?.work?.step?.kind ?? "working") : runKind;
					const modelLabel = primary?.model?.model ?? null;
					const providerId = primary?.model?.provider ?? null;
					const thinkingLevel = primary?.model?.thinking ?? null;
					sessions.push({
						session,
						name: row.name || primary?.name || session.slice(0, 8),
						project,
						projectId,
						state: stepKind,
						model: modelLabel,
						provider: providerId,
						thinking: thinkingLevel,
						viewers,
						lastActivityAt: primary?.lastActivityAt ?? 0,
					});
					await convWatch.stop();
				} catch {
					// Skip unreadable or archived sessions cleanly
				}
			}
		} finally {
			await watched.stop();
		}
	}, ctx);

	sessions.sort((a, b) => b.lastActivityAt - a.lastActivityAt);
	return sessions;
}

export default defineFacet((host) => {
	serveSelections(host, [LiveSessions, LiveProjects]);

	contribute(host, ttyPlugin.id("http-bridge"), (self) => {
		const runtime = self.registry(ServerRuntime);

		self.contribute(Http, {
			routes: {
				"GET /chat/sessions": {
					public: true,
					handler: async (request, ctx): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						const serverHost = runtime.value?.host;
						if (!serverHost) {
							return { kind: "json", value: { ok: true, sessions: [] } };
						}
						const sessions = await listLiveSessions(serverHost, ctx);
						return {
							kind: "json",
							headers: { "cache-control": "no-store" },
							value: { ok: true, sessions },
						};
					},
				},

				"GET /chat/history": {
					public: true,
					handler: async (request, ctx): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						const session = (request.query.get("session") ?? "").trim() as SessionId;
						if (!session) {
							return { kind: "error", status: 400, message: "bottle.chat: ?session=<id> required" };
						}
						const limit = Math.max(1, Math.min(100, Number(request.query.get("limit") ?? 30) || 30));
						const serverHost = runtime.value?.host;
						if (!serverHost) {
							return { kind: "error", status: 503, message: "bottle.chat: server runtime unavailable" };
						}
						const result = await serverHost.root(async (root) => {
							const stream = await root.get(TtySessionStream, { session });
							return stream.history({ limit }, ctx);
						}, ctx);
						return {
							kind: "json",
							headers: { "cache-control": "no-store" },
							value: { ok: true, session, ...result },
						};
					},
				},

				"POST /chat/send": {
					public: true,
					handler: async (request, ctx): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						const body = (await request.json(65536)) as {
							session?: string;
							text?: string;
							whenBusy?: "steer" | "followUp";
							authorName?: string;
							requestId?: string;
						} | null;
						const session = (body?.session ?? "").trim() as SessionId;
						const text = (body?.text ?? "").trim();
						if (!session || !text) {
							return { kind: "error", status: 400, message: "bottle.chat: session and text required" };
						}
						const serverHost = runtime.value?.host;
						if (!serverHost) {
							return { kind: "error", status: 503, message: "bottle.chat: server runtime unavailable" };
						}
						const reqId = (body?.requestId ?? "").trim() || uuidv7();
						const authorName = (body?.authorName ?? "").trim() || "tty";
						await serverHost.root(async (root) => {
							const ctrl = await root.get(SessionControl, { session });
							await ctrl.send(
								{
									text,
									author: { kind: "plugin", plugin: PLUGIN_NAME, name: authorName },
									requestId: reqId,
									...(body?.whenBusy ? { whenBusy: body.whenBusy } : {}),
								},
								ctx,
							);
						}, ctx);
						return { kind: "json", value: { ok: true, session, requestId: reqId } };
					},
				},

				"GET /chat/focus": {
					public: true,
					handler: async (request): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						return {
							kind: "json",
							headers: { "cache-control": "no-store" },
							value: { ok: true, focus: focusedSession },
						};
					},
				},

				"POST /chat/focus": {
					public: true,
					handler: async (request): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						const body = (await request.json(4096)) as { session?: string } | null;
						const session = (body?.session ?? "").trim();
						if (!session) {
							return { kind: "error", status: 400, message: "bottle.chat: session required" };
						}
						setFocusedSession(session);
						return { kind: "json", value: { ok: true, focus: focusedSession } };
					},
				},

				"POST /chat/model": {
					public: true,
					handler: async (request, ctx): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						const body = (await request.json(4096)) as {
							session?: string;
							model?: string;
							thinking?: string;
						} | null;
						const session = (body?.session ?? "").trim() as SessionId;
						if (!session) {
							return { kind: "error", status: 400, message: "bottle.chat: session required" };
						}
						const serverHost = runtime.value?.host;
						if (!serverHost) {
							return { kind: "error", status: 503, message: "bottle.chat: server runtime unavailable" };
						}
						const updated = await serverHost.root(async (root) => {
							const things = await root.get(ThingsList, { workspace: session, kind: AgentKind.name, from: "" });
							const tWatch = await things.list.watch(ctx);
							tWatch.start(async () => {});
							const own = tWatch.value.rows.find((r: { from: unknown }) => r.from === null);
							await tWatch.stop();
							if (!own) throw new Error("agent thing not found");
							const thing = idOf(AgentKind, own);
							const agent = await root.get(AgentKind.contract, { workspace: session, thing });
							const convWatch = await agent.conversations.watch(ctx);
							convWatch.start(async () => {});
							const mainKey = agent.main.value;
							const primary = convWatch.value.rows.find((c) => c.conversation === mainKey) ?? convWatch.value.rows[0];
							await convWatch.stop();
							const cur = primary?.model;
							if (!cur) throw new Error("session has no active model configured yet");
							const next = {
								provider: cur.provider,
								model: (body?.model?.trim() || cur.model) as typeof cur.model,
								thinking: (body?.thinking?.trim() || cur.thinking) as typeof cur.thinking,
							};
							await agent.setModel({ model: next }, ctx);
							return next;
						}, ctx);
						return { kind: "json", value: { ok: true, session, model: updated } };
					},
				},

				"POST /chat/rename": {
					public: true,
					handler: async (request, ctx): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						const body = (await request.json(4096)) as { target?: string; session?: string; name?: string } | null;
						const target = (body?.target ?? body?.session ?? "").trim() as WorkspaceId;
						const name = (body?.name ?? "").trim().slice(0, 200);
						if (!target || !name) {
							return { kind: "error", status: 400, message: "bottle.chat: target and name required" };
						}
						const serverHost = runtime.value?.host;
						if (!serverHost) {
							return { kind: "error", status: 503, message: "bottle.chat: server runtime unavailable" };
						}
						await serverHost.root(async (root) => {
							const ws = await root.get(Workspace, { workspace: target });
							await ws.setName({ name }, ctx);
						}, ctx);
						return { kind: "json", value: { ok: true, target, name } };
					},
				},

				"POST /chat/stop": {
					public: true,
					handler: async (request, ctx): Promise<HttpResponse> => {
						if (!authorizeRequest(request)) {
							return { kind: "error", status: 403, message: "bottle.chat: loopback or bearer token required" };
						}
						const body = (await request.json(4096)) as { session?: string } | null;
						const session = (body?.session ?? "").trim() as SessionId;
						if (!session) {
							return { kind: "error", status: 400, message: "bottle.chat: session required" };
						}
						const serverHost = runtime.value?.host;
						if (!serverHost) {
							return { kind: "error", status: 503, message: "bottle.chat: server runtime unavailable" };
						}
						const res = await serverHost.root(async (root) => {
							const ctrl = await root.get(SessionControl, { session });
							return ctrl.stop({}, ctx);
						}, ctx);
						return { kind: "json", value: { ok: true, session, stopped: res.stopped } };
					},
				},
			},

			sockets: {
				"/chat/ws": {
					public: true,
					handler: async (socket: WebSocketHandle, request: HttpRequest, ctx): Promise<void> => {
						if (!authorizeRequest(request)) {
							socket.close(4403, "loopback or bearer token required");
							return;
						}
						const session = (request.query.get("session") ?? "").trim() as SessionId;
						if (!session) {
							socket.close(4400, "session query param required");
							return;
						}
						const serverHost = runtime.value?.host;
						if (!serverHost) {
							socket.close(1011, "server runtime unavailable");
							return;
						}
						setFocusedSession(session);

						const sendJson = (payload: unknown) => {
							if (socket.readyState === 1) {
								socket.send(JSON.stringify(payload));
							}
						};

						let closed = false;
						const closePromise = new Promise<void>((resolve) => {
							socket.on("close", () => {
								closed = true;
								resolve();
							});
							socket.on("error", () => {
								closed = true;
								resolve();
							});
						});

						// Incoming commands from TTY client over the same WebSocket
						socket.on("message", (rawData) => {
							void (async () => {
								try {
									const msg = JSON.parse(String(rawData)) as {
										type?: string;
										text?: string;
										whenBusy?: "steer" | "followUp";
										authorName?: string;
									};
									if (msg.type === "send" && msg.text?.trim()) {
										await serverHost.root(async (root) => {
											const ctrl = await root.get(SessionControl, { session });
											await ctrl.send(
												{
													text: msg.text!.trim(),
													author: {
														kind: "plugin",
														plugin: PLUGIN_NAME,
														name: msg.authorName?.trim() || "tty",
													},
													requestId: uuidv7(),
													...(msg.whenBusy ? { whenBusy: msg.whenBusy } : {}),
												},
												ctx,
											);
										}, ctx);
										sendJson({ type: "ack", action: "send" });
									} else if (msg.type === "stop") {
										const res = await serverHost.root(async (root) => {
											const ctrl = await root.get(SessionControl, { session });
											return ctrl.stop({}, ctx);
										}, ctx);
										sendJson({ type: "ack", action: "stop", stopped: res.stopped });
									}
								} catch (err) {
									sendJson({
										type: "error",
										message: err instanceof Error ? err.message : String(err),
									});
								}
							})();
						});

						// Subscribe to live Durable updates via TtySessionStream
						try {
							await serverHost.root(async (root) => {
								const stream = await root.get(TtySessionStream, { session });
								const watch = await stream.live.watch(ctx);
								let lastSent = "";
								const emit = (val: unknown) => {
									if (closed) return;
									const serialized = JSON.stringify({ type: "snapshot", session, data: val });
									if (serialized !== lastSent) {
										lastSent = serialized;
										if (socket.readyState === 1) socket.send(serialized);
									}
								};
								emit(watch.value);
								watch.start(async (val) => {
									emit(val);
								});
								const ping = setInterval(() => {
									sendJson({ type: "ping", ts: Date.now() });
								}, 20_000);
								try {
									await closePromise;
								} finally {
									clearInterval(ping);
									await watch.stop();
								}
							}, ctx);
						} catch (err) {
							sendJson({
								type: "error",
								message: err instanceof Error ? err.message : String(err),
							});
							socket.close(1011, "stream error");
						}
					},
				},
			},
		});
	});
});
