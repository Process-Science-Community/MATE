/**
 * SSE frame parsing (docs/k8s/ha/03-bus.md §4.5): the server sends named
 * control frames (`event: hello|reset|drain`) whose `data: {}` is not an
 * envelope; handing it to a listener would crash consumers reading `topic`.
 */
import { expect, test } from "vitest";
import { frameData } from "./ws";

test("message frames yield their data, with or without an id line", () => {
  expect(frameData('data: {"topic":"job.queued"}')).toBe('{"topic":"job.queued"}');
  expect(frameData('id: local-ab12cd34:7\ndata: {"topic":"x"}')).toBe('{"topic":"x"}');
});

test("control frames and keep-alives yield nothing", () => {
  expect(frameData("event: hello\nid: local-ab12cd34:0\ndata: {}")).toBeNull();
  expect(frameData("event: reset\nid: e:9\ndata: {}")).toBeNull();
  expect(frameData(": ping")).toBeNull();
});
