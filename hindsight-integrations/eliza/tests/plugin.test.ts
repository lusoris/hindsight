import type { Memory, Provider, Validator } from "@elizaos/core";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  type createHindsightEvaluator,
  createHindsightPlugin,
  type HindsightClient,
} from "../src/index.js";
import { AGENT_ID, USER_ID, agentMessage, mockClient, runtime, userMessage } from "./helpers.js";

type RetainEvaluator = ReturnType<typeof createHindsightEvaluator>;

function getProvider(plugin: ReturnType<typeof createHindsightPlugin>): Provider {
  const provider = plugin.providers?.[0];
  if (!provider) throw new Error("provider missing");
  return provider;
}

function getEvaluator(plugin: ReturnType<typeof createHindsightPlugin>) {
  const evaluator = plugin.evaluators?.[0];
  if (!evaluator) throw new Error("evaluator missing");
  // Plugin exposes only the installed core's contract, but the evaluator implements both.
  return evaluator as typeof evaluator & RetainEvaluator;
}

async function runCore1Evaluator(
  evaluator: { validate: Validator; handler: RetainEvaluator["handler"] },
  message: Memory,
  responses?: Memory[]
) {
  const state = { values: {}, data: {}, text: "" };
  if (!(await evaluator.validate(runtime, message, state))) return;
  const callback = vi.fn(async () => []);
  await evaluator.handler(runtime, message, state, {}, callback, responses);
}

// Core 2 runs deterministic evaluators without asking a model for output.
async function runCore2Evaluator(
  evaluator: ReturnType<typeof getEvaluator>,
  message: Memory,
  responses?: Memory[]
) {
  const context = {
    runtime,
    message,
    options: { responses },
    state: { values: {}, data: {}, text: "" },
    prepared: undefined,
  };
  if (!(await evaluator.shouldRun(context))) return;
  const output = evaluator.resolveOutput(context);
  expect(output).toBeDefined();
  for (const processor of evaluator.processors) {
    await processor.process({ ...context, output, evaluatorName: evaluator.name });
  }
}

describe("createHindsightPlugin", () => {
  let client: HindsightClient;

  beforeEach(() => {
    client = mockClient();
  });

  it("registers a recall provider and a retain evaluator by default", () => {
    const plugin = createHindsightPlugin({ client });
    expect(plugin.providers).toHaveLength(1);
    expect(plugin.evaluators).toHaveLength(1);
    expect(getProvider(plugin).name).toBe("HINDSIGHT_MEMORY");
    expect(getEvaluator(plugin).name).toBe("HINDSIGHT_RETAIN");
  });

  it("can disable both recall and retain", () => {
    const plugin = createHindsightPlugin({
      client,
      recall: { enabled: false },
      retain: { enabled: false },
    });
    expect(plugin.providers).toHaveLength(0);
    expect(plugin.evaluators).toHaveLength(0);
  });

  it("can disable only recall, keeping the retain evaluator", () => {
    const plugin = createHindsightPlugin({ client, recall: { enabled: false } });
    expect(plugin.providers).toHaveLength(0);
    expect(plugin.evaluators).toHaveLength(1);
    expect(getEvaluator(plugin).name).toBe("HINDSIGHT_RETAIN");
  });

  it("can disable only retain, keeping the recall provider", () => {
    const plugin = createHindsightPlugin({ client, retain: { enabled: false } });
    expect(plugin.providers).toHaveLength(1);
    expect(plugin.evaluators).toHaveLength(0);
    expect(getProvider(plugin).name).toBe("HINDSIGHT_MEMORY");
  });

  it("carries the package name and description on the plugin", () => {
    const plugin = createHindsightPlugin({ client });
    expect(plugin.name).toBe("@vectorize-io/hindsight-eliza");
    expect(typeof plugin.description).toBe("string");
  });

  describe("recall provider", () => {
    it("recalls memories and formats them for the prompt", async () => {
      const provider = getProvider(createHindsightPlugin({ client }));
      const result = await provider.get(runtime, userMessage("What theme do I like?"), {} as never);

      expect(client.recall).toHaveBeenCalledWith(
        USER_ID,
        "What theme do I like?",
        expect.any(Object)
      );
      expect(result.text).toContain("User prefers dark mode");
      expect(result.text).toContain("User lives in Berlin");
      expect(result.values?.hindsightMemoryCount).toBe(2);
    });

    it("defaults the bank to the message entityId but honours an override", async () => {
      const provider = getProvider(createHindsightPlugin({ client, bank: "team-bank" }));
      await provider.get(runtime, userMessage("hi"), {} as never);
      expect(client.recall).toHaveBeenCalledWith("team-bank", "hi", expect.any(Object));
    });

    it("returns empty text for an empty message without calling recall", async () => {
      const provider = getProvider(createHindsightPlugin({ client }));
      const result = await provider.get(runtime, userMessage("   "), {} as never);
      expect(client.recall).not.toHaveBeenCalled();
      expect(result.text).toBe("");
    });

    it("never throws when recall fails", async () => {
      (client.recall as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error("down"));
      const provider = getProvider(createHindsightPlugin({ client }));
      const result = await provider.get(runtime, userMessage("hello"), {} as never);
      expect(result.text).toBe("");
      expect(result.data?.hindsightError).toBe("down");
    });

    it("passes recall options through to the client", async () => {
      const provider = getProvider(
        createHindsightPlugin({
          client,
          recall: { budget: "high", types: ["world"], includeEntities: true, maxTokens: 500 },
        })
      );
      await provider.get(runtime, userMessage("q"), {} as never);
      expect(client.recall).toHaveBeenCalledWith(USER_ID, "q", {
        budget: "high",
        types: ["world"],
        includeEntities: true,
        maxTokens: 500,
      });
    });
  });

  it("retains the same user turn exactly once on each core", async () => {
    const message = userMessage("hello");
    const core1 = mockClient();
    const core2 = mockClient();

    await runCore1Evaluator(getEvaluator(createHindsightPlugin({ client: core1 })), message);
    await runCore2Evaluator(getEvaluator(createHindsightPlugin({ client: core2 })), message);

    expect(core1.retain).toHaveBeenCalledExactlyOnceWith(USER_ID, "hello", expect.any(Object));
    expect(core2.retain).toHaveBeenCalledExactlyOnceWith(USER_ID, "hello", expect.any(Object));
  });

  describe.each([
    { core: 1, run: runCore1Evaluator },
    { core: 2, run: runCore2Evaluator },
  ])("core $core textless turns", ({ run }) => {
    it("retains a nonblank reply in the user's bank when enabled", async () => {
      const evaluator = getEvaluator(
        createHindsightPlugin({ client, retain: { includeAgentMessages: true } })
      );
      await run(evaluator, userMessage(undefined), [agentMessage(" "), agentMessage(" answer ")]);
      expect(client.retain).toHaveBeenCalledExactlyOnceWith(USER_ID, "answer", expect.any(Object));
    });

    it("skips a nonblank reply when agent messages are disabled", async () => {
      const bank = vi.fn(() => USER_ID);
      const evaluator = getEvaluator(createHindsightPlugin({ client, bank }));
      await run(evaluator, userMessage(undefined), [agentMessage("answer")]);
      expect(bank).not.toHaveBeenCalled();
      expect(client.retain).not.toHaveBeenCalled();
    });

    it("skips blank replies even when agent messages are enabled", async () => {
      const bank = vi.fn(() => USER_ID);
      const evaluator = getEvaluator(
        createHindsightPlugin({ client, bank, retain: { includeAgentMessages: true } })
      );
      await run(evaluator, userMessage("  "), [agentMessage(" "), agentMessage("")]);
      expect(bank).not.toHaveBeenCalled();
      expect(client.retain).not.toHaveBeenCalled();
    });
  });

  describe("core 1 retain evaluator", () => {
    it("retains only the incoming user message by default", async () => {
      const evaluator = getEvaluator(createHindsightPlugin({ client }));
      await runCore1Evaluator(evaluator, userMessage("hello"), [agentMessage("answer")]);
      expect(client.retain).toHaveBeenCalledExactlyOnceWith(USER_ID, "hello", expect.any(Object));
    });

    it("skips the agent's own message by default", async () => {
      const evaluator = getEvaluator(createHindsightPlugin({ client }));
      await runCore1Evaluator(evaluator, agentMessage("my reply"));
      expect(client.retain).not.toHaveBeenCalled();
    });

    it("retains the agent's own message when includeAgentMessages is set", async () => {
      const evaluator = getEvaluator(
        createHindsightPlugin({ client, retain: { includeAgentMessages: true } })
      );
      await runCore1Evaluator(evaluator, agentMessage("my reply"));
      expect(client.retain).toHaveBeenCalledExactlyOnceWith(
        AGENT_ID,
        "my reply",
        expect.any(Object)
      );
    });

    it("retains replies in the user's bank when includeAgentMessages is set", async () => {
      const evaluator = getEvaluator(
        createHindsightPlugin({ client, retain: { includeAgentMessages: true } })
      );
      await runCore1Evaluator(evaluator, userMessage("hello"), [agentMessage("answer")]);
      expect(client.retain).toHaveBeenCalledTimes(2);
      expect(client.retain).toHaveBeenCalledWith(USER_ID, "hello", expect.any(Object));
      expect(client.retain).toHaveBeenCalledWith(USER_ID, "answer", expect.any(Object));
    });

    it("rejects empty text in validate before calling the handler", async () => {
      const evaluator = getEvaluator(createHindsightPlugin({ client }));
      const handler = vi.spyOn(evaluator, "handler");
      await runCore1Evaluator(evaluator, userMessage("   "));
      expect(handler).not.toHaveBeenCalled();
      expect(client.retain).not.toHaveBeenCalled();
    });
  });

  describe("core 2 retain evaluator", () => {
    it("retains the incoming user message", async () => {
      const evaluator = getEvaluator(createHindsightPlugin({ client, retain: { async: false } }));
      const message = userMessage("Remember I like dark mode");
      await runCore2Evaluator(evaluator, message);
      expect(client.retain).toHaveBeenCalledWith(USER_ID, "Remember I like dark mode", {
        async: false,
        tags: undefined,
        metadata: undefined,
      });
    });

    it("requires message text by default", async () => {
      const evaluator = getEvaluator(createHindsightPlugin({ client }));
      const context = { runtime, options: {} };
      expect(await evaluator.shouldRun({ ...context, message: userMessage("  ") })).toBe(false);
      expect(await evaluator.shouldRun({ ...context, message: userMessage("hi") })).toBe(true);
    });

    it("rejects textless turns before processing when no reply has text", async () => {
      const evaluator = getEvaluator(
        createHindsightPlugin({ client, retain: { includeAgentMessages: true } })
      );
      const context = { runtime, message: userMessage(undefined) };
      await expect(evaluator.shouldRun({ ...context, options: {} })).resolves.toBe(false);
      await expect(
        evaluator.shouldRun({ ...context, options: { responses: [agentMessage(" ")] } })
      ).resolves.toBe(false);
    });

    it("skips the agent's own message by default", async () => {
      const evaluator = getEvaluator(createHindsightPlugin({ client, retain: { async: false } }));
      const agentMsg = agentMessage("my reply");
      await runCore2Evaluator(evaluator, agentMsg);
      expect(client.retain).not.toHaveBeenCalled();
    });

    it("retains agent replies when includeAgentMessages is set", async () => {
      const evaluator = getEvaluator(
        createHindsightPlugin({ client, retain: { async: false, includeAgentMessages: true } })
      );
      const message = userMessage("hello");
      const responses = [agentMessage("agent answer")];
      await runCore2Evaluator(evaluator, message, responses);
      expect(client.retain).toHaveBeenCalledTimes(2);
      expect(client.retain).toHaveBeenCalledWith(USER_ID, "hello", expect.any(Object));
      expect(client.retain).toHaveBeenCalledWith(USER_ID, "agent answer", expect.any(Object));
    });

    it("does not reject the turn when retain fails (async mode)", async () => {
      (client.retain as ReturnType<typeof vi.fn>).mockRejectedValue(new Error("boom"));
      const evaluator = getEvaluator(createHindsightPlugin({ client }));
      await expect(runCore2Evaluator(evaluator, userMessage("hi"))).resolves.toBeUndefined();
      expect(client.retain).toHaveBeenCalledExactlyOnceWith(USER_ID, "hi", expect.any(Object));
    });
  });
});
