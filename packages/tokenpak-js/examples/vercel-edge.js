/**
 * Fetch-compatible context preview. Bundle this file with the built SDK.
 * The endpoint returns the exact user message to pass to a model.
 * It never forwards the submitted context to another service.
 */
import { TokenPak } from '../dist/browser.mjs';

export const config = { runtime: 'edge' };

function json(status, value) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
  });
}

export default async function handler(request) {
  if (request.method !== 'POST') return json(405, { error: 'Use POST' });
  let data;
  try {
    data = await request.json();
  } catch {
    return json(400, { error: 'Expected JSON' });
  }
  const { messages = [], userQuestion } = data ?? {};
  if (typeof userQuestion !== 'string' || !userQuestion.trim() ||
      !Array.isArray(messages) || messages.some(m =>
        !['user', 'assistant'].includes(m?.role) || typeof m.content !== 'string')) {
    return json(400, { error: 'Supply userQuestion and optional text messages' });
  }

  const pack = new TokenPak({ metadata: { task: 'Review the latest question', source: 'edge' } });
  pack.add({ type: 'instructions', id: 'question', priority: 'critical', content: userQuestion });
  messages.slice(-10).forEach((message, index) => {
    pack.add({
      type: 'conversation', id: 'turn_' + index, priority: 'low',
      content: message.role + ': ' + message.content,
    });
  });

  try {
    const result = pack.compile({ strict: true, maxPromptTokens: 4000 });
    return json(200, {
      messages: [{ role: 'user', content: result.toPrompt() }],
      estimatedPromptTokens: result.promptTokens,
      dropped: result.report.blocksDropped,
    });
  } catch (error) {
    if (error instanceof RangeError) return json(422, { error: 'The question exceeds the prompt budget' });
    if (error instanceof TypeError) return json(400, { error: 'Invalid text input' });
    throw error;
  }
}
