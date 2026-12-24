// 只接受当前 EventSource 的事件。断线重连后，旧游标上的修正快照仍然有效。
export function sessionStream() {
    let stream = null;
    let lastCursor = null;

    function detach() {
        if (stream) {
            stream.close();
            stream = null;
        }
        lastCursor = null;
    }

    function attach(current, { open, disconnect, ...handlers }) {
        if (stream) return;
        const source = new EventSource(current.url("/stream"));
        stream = source;
        source.addEventListener("open", () => {
            if (stream === source) open();
        });
        for (const [type, handle] of Object.entries(handlers)) {
            source.addEventListener(type, event => {
                if (stream !== source) return;
                // EventSource 将断线通知和服务端名为 error 的消息派发给同一监听器。
                if (typeof event.data !== "string") {
                    if (type === "error") disconnect();
                    return;
                }
                if (type !== "snapshot" && event.lastEventId === lastCursor) return;
                lastCursor = event.lastEventId;
                handle(JSON.parse(event.data));
            });
        }
    }

    return { attach, detach, get cursor() { return lastCursor; } };
}
