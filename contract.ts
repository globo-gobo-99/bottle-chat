// Bottle-Chat contract (`roam.tty.stream`): server-admitted live view of a session's main conversation
// served from the session worker so `server.ts` can fan out real-time WebSocket/HTTP updates to local TTY clients.
import { arr, int, method, obj, opt, Session, SessionId, str, unknown } from "@earendil-works/pi-roam/v1";
import { ttyPlugin } from "./plugin.ts";

export const TtySessionStream = ttyPlugin.remote("stream", {
	version: 1,
	params: { session: SessionId },
	hostAddress: ({ session }) => Session({ session }),
	admission: obj({}),
	state: {
		/** Projected live snapshot: `{ conversation, state, streamingText, activeTools, entries }`. */
		live: unknown(),
	},
	methods: {
		history: method(
			obj({ limit: opt(int({ min: 1, max: 100 })) }),
			obj({ conversation: str(), entries: arr(unknown()) }),
		),
	},
});
