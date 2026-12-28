"use client";

import { useEffect, useRef, useState } from "react";
import { Send } from "lucide-react";

import { PanelNotice } from "@/components/module-panel";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

import { useCdeChat, useSendChat } from "./queries";

export function ChatPanel({
  logId,
  driftKey,
  ready,
}: {
  logId: string;
  driftKey: string;
  /** Both provider keys are saved. */
  ready: boolean;
}) {
  const [question, setQuestion] = useState("");
  const chat = useCdeChat(logId, driftKey);
  const send = useSendChat(logId);
  const history = chat.data?.chat_history ?? [];
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight });
  }, [history.length]);

  return (
    <div className="space-y-3">
      <div
        ref={scrollRef}
        role="log"
        aria-label="Conversation"
        tabIndex={0}
        className="max-h-72 min-h-32 space-y-2 overflow-y-auto rounded-md border bg-muted/20 p-3"
      >
        {chat.isError && !chat.data ? (
          <p className="py-4 text-center text-sm text-muted-foreground">
            The earlier conversation could not be loaded.
          </p>
        ) : history.length === 0 && !chat.isLoading ? (
          <p className="py-4 text-center text-sm text-muted-foreground">
            Ask a follow-up about the explanation, for example:{" "}
            <em>Which policy change explains the new pre-approval step?</em>
          </p>
        ) : (
          history.map(([q, a], i) => (
            <div key={i} className="space-y-1.5 text-sm break-words">
              <div className="rounded-md bg-muted px-3 py-1.5">
                <span className="font-semibold">You:</span> {q}
              </div>
              <div className="rounded-md bg-card px-3 py-2 leading-relaxed whitespace-pre-wrap">
                <span className="font-semibold">Assistant:</span> {a}
              </div>
            </div>
          ))
        )}
      </div>

      {send.isError && (
        <PanelNotice tone="error">No answer: {send.error.message}</PanelNotice>
      )}

      <form
        className="flex items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          const user_question = question.trim();
          if (!user_question || send.isPending) return;
          send.mutate(
            { drift_key: driftKey, user_question },
            { onSuccess: () => setQuestion("") },
          );
        }}
      >
        <Input
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          aria-label="Question about this drift"
          placeholder="Ask about this drift's evidence…"
          disabled={!ready || send.isPending}
        />
        <Button
          type="submit"
          size="icon"
          aria-label={send.isPending ? "Waiting for the answer" : "Send"}
          disabled={!ready || send.isPending || !question.trim()}
        >
          <Send aria-hidden />
        </Button>
      </form>
    </div>
  );
}
