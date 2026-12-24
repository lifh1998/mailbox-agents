import { modePicker } from "../jobs/modes.js";

export function messageComposer(send) {
    const modes = modePicker(document.querySelector("#mode-picker"));
    const form = document.querySelector("#message-form");
    const question = document.querySelector("#question");
    const button = document.querySelector("#send");
    const suggestions = document.querySelector("#suggestions");

    form.addEventListener("submit", (event) => {
        event.preventDefault();
        send(question.value.trim(), modes.value);
    });
    question.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
            event.preventDefault();
            form.requestSubmit();
        }
    });

    function refill(text) {
        question.value = text;
        question.focus();
    }

    function configure(profile) {
        modes.enable(profile.modes);
        const examples = profile.examples || [];
        suggestions.hidden = examples.length === 0;
        suggestions.replaceChildren(...examples.map(({ label, text }) => {
            const button = document.createElement("button");
            button.type = "button";
            button.textContent = label;
            button.disabled = true;
            button.addEventListener("click", () => refill(text));
            return button;
        }));
    }

    return {
        configure, refill,
        clear() { question.value = ""; },
        reset(job) {
            question.value = "";
            modes.restore(job);
        },
        update(canAsk, activeJob) {
            modes.update(!canAsk, activeJob);
            button.disabled = question.disabled = !canAsk;
            for (const example of suggestions.children) example.disabled = !canAsk;
        },
    };
}
