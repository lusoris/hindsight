import type { Evaluator, IAgentRuntime, Memory } from "@elizaos/core";
import type { HindsightClient } from "./client.js";
import { type BankResolver, type RetainOptions, resolveBank } from "./options.js";

interface RetainContext {
  runtime: IAgentRuntime;
  message: Memory;
  options: { responses?: Memory[] };
}

/**
 * Builds the retain evaluator. Evaluators run after the agent has processed a
 * turn, which is the natural moment to persist new memories. By default it
 * stores the incoming message; set `includeAgentMessages` to also store the
 * agent's replies. Retain is fire-and-forget by default so it never adds
 * latency to the conversation.
 */
export function createHindsightEvaluator(
  client: HindsightClient,
  bank: BankResolver | undefined,
  options: RetainOptions = {}
) {
  const isAsync = options.async ?? true;

  const retain = (bankId: string, text: string): Promise<unknown> => {
    const promise = client
      .retain(bankId, text, {
        async: isAsync,
        tags: options.tags,
        metadata: options.metadata,
      })
      .catch(() => undefined);
    return isAsync ? Promise.resolve() : promise;
  };

  const hasText = (message: Memory) => Boolean(message.content?.text?.trim());
  const hasTurnText = (message: Memory, responses?: Memory[]) =>
    hasText(message) || Boolean(options.includeAgentMessages && responses?.some(hasText));

  const retainTurn = async (
    runtime: IAgentRuntime,
    message: Memory,
    responses?: Memory[]
  ): Promise<undefined> => {
    if (!hasTurnText(message, responses)) return;
    const bankId = resolveBank(bank, message);
    const fromAgent = message.entityId === runtime.agentId;
    const text = message.content?.text?.trim();
    if (text && (!fromAgent || options.includeAgentMessages)) {
      await retain(bankId, text);
    }

    if (options.includeAgentMessages && responses?.length) {
      for (const response of responses) {
        const responseText = response.content?.text?.trim();
        if (responseText) await retain(bankId, responseText);
      }
    }
  };

  const evaluator = {
    name: "HINDSIGHT_RETAIN",
    description: "Persists conversation messages to Hindsight long-term memory.",

    // Core 2 runs the processor with the original turn. No model output is needed.
    schema: { type: "object", properties: {} },
    shouldRun: ({ message, options }: RetainContext) =>
      Promise.resolve(hasTurnText(message, options.responses)),
    prompt: () => "",
    resolveOutput: () => ({}),
    processors: [
      {
        process: ({ runtime, message, options }: RetainContext) =>
          retainTurn(runtime, message, options.responses),
      },
    ],

    // Core 1 only supplies replies to the handler, so defer the full check to retainTurn.
    alwaysRun: true,
    examples: [],
    validate: (_runtime: IAgentRuntime, message: Memory) =>
      Promise.resolve(hasText(message) || options.includeAgentMessages === true),
    handler: (
      runtime: IAgentRuntime,
      message: Memory,
      _state?: unknown,
      _options?: unknown,
      _callback?: unknown,
      responses?: Memory[]
    ) => retainTurn(runtime, message, responses),
  };
  // Keep the emitted declaration structural. Core 1's Evaluator is not generic.
  return evaluator satisfies Evaluator;
}
