import { useEffect, useRef, useState } from "preact/hooks";
import type { ComponentChildren } from "preact";
import { toast } from "../store";
import { AsyncButton } from "./UI";

// A prompt to paste into an agent chat, and a button that copies it. Where the clipboard is blocked, the prompt is
// selected so the reader can copy it by hand.
export function AgentPrompt({
    prompt,
    label,
    copy,
    placeholder,
    rows = 8,
    children,
}: {
    prompt: string;
    label: string;
    copy: string;
    placeholder: string;
    rows?: number;
    // More actions after the copy button
    children?: ComponentChildren;
}) {
    const field = useRef<HTMLTextAreaElement>(null);
    const [copyError, setCopyError] = useState("");
    useEffect(() => setCopyError(""), [prompt]);
    return (
        <>
            <label class="op-prompt">
                {label}
                <textarea
                    ref={field}
                    class="mono"
                    rows={rows}
                    readOnly
                    spellcheck={false}
                    value={prompt}
                    placeholder={placeholder}
                />
            </label>
            {copyError && (
                <p role="alert" class="bad-text">
                    {copyError}
                </p>
            )}
            <div class="actions op-setup-actions">
                <AsyncButton
                    class="btn primary"
                    disabled={!prompt}
                    run={async () => {
                        try {
                            await navigator.clipboard.writeText(prompt);
                            setCopyError("");
                            toast(
                                "Prompt copied. Paste it into your agent chat.",
                            );
                        } catch {
                            setCopyError(
                                "Clipboard is unavailable. Select and copy the prompt above.",
                            );
                            field.current?.focus();
                            field.current?.select();
                        }
                    }}
                >
                    {copy}
                </AsyncButton>
                {children}
            </div>
        </>
    );
}
