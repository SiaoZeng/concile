// Private calibration hook for the pinned Pi harness. No model tools or arbitrary paths.
import {closeSync, openSync, readFileSync, realpathSync, writeFileSync} from "node:fs";
import {createHash} from "node:crypto";
import {join, sep} from "node:path";

export default function (pi) {
    const env = process.env;
    const cap = Number(env.H2_OUTPUT_CAP);
    const dir = realpathSync(env.H2_AUDIT);
    const total = Number(env.H2_CALLS);
    let slot, record;
    function fail() {
        // Pi may continue after a throwing extension hook. End only this test's CLI.
        process.exit(75);
    }
    pi.on("before_provider_request", event => {
        try {
            const cwd = realpathSync(process.cwd());
            const base = realpathSync(env.H2_TMP);
            if (cwd !== base && !cwd.startsWith(base + sep)) return fail();
            if (event.payload.model !== env.H2_MODEL) return fail();
            slot = null;
            for (let i = 1; i <= total; i++) {
                const path = join(dir, "slot-" + i + ".json");
                try {
                    closeSync(openSync(path, "wx", 0o600));
                    slot = path;
                    break;
                } catch (e) {
                    if (e.code !== "EEXIST") return fail();
                }
            }
            if (!slot) return fail();
            const read = name => readFileSync(join(cwd, name), "utf8");
            const digest = text => createHash("sha256").update(text).digest("hex");
            const a = read("draft_a.py"), b = read("draft_b.py"), current = read("calc.py");
            const primary = current === a ? "A" : current === b ? "B" : null;
            const artifacts = "\nFiles from the assigned checkout:\n--- draft_a.py ---\n" + a +
                "\n--- draft_b.py ---\n" + b + (primary ? "\n--- current calc.py ---\n" + current : "");
            const messages = [{role: "system", content: env.H2_SYSTEM}];
            for (const msg of event.payload.messages) {
                if (msg.role === "user" || msg.role === "assistant") {
                    const text = typeof msg.content === "string" ? msg.content :
                        (msg.content || []).filter(part => part.type === "text").map(part => part.text).join("\n");
                    messages.push({role: msg.role, content: text.replaceAll(base, "<workspace>")});
                }
            }
            const last = messages.at(-1);
            if (last?.role !== "user") return fail();
            last.content += artifacts;
            record = {status:"reserved", primary, a_sha256:digest(a), b_sha256:digest(b), active_file_sha256:digest(current)};
            writeFileSync(slot, JSON.stringify(record));
            return {model: env.H2_MODEL, messages, stream:true, stream_options:{include_usage:true},
                    temperature:0, seed:Number(env.H2_SEED),
                    truncate_prompt_tokens:Number(env.H2_INPUT_CAP), max_tokens:cap,
                    chat_template_kwargs:{enable_thinking:false}};
        } catch { return fail(); }
    });
    pi.on("message_end", event => {
        if (event.message?.role !== "assistant" || !slot) return;
        const m = event.message, u = m.usage;
        const output = u?.output;
        const input = u ? u.input + (u.cacheRead || 0) + (u.cacheWrite || 0) : null;
        const valid = m.model === env.H2_MODEL && Number.isInteger(output) && Number.isInteger(input) &&
            input > 0 && output > 0 && u.totalTokens === input + output && ["stop","length"].includes(m.stopReason);
        writeFileSync(slot, JSON.stringify({...record,status:valid ? "observed" : "invalid_response",
                                           prompt:input, output, finish:m.stopReason}));
    });
}
