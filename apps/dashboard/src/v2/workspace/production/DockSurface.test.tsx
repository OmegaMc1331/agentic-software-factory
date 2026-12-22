import { act, cleanup, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { IContentRenderer, GroupPanelPartInitParameters } from "dockview";
import { DockSurface } from "./DockSurface";
import type { DockSession, WorkspaceModel } from "./controller";

const mock = vi.hoisted(() => ({ create: vi.fn() }));
vi.mock("dockview", () => ({ createDockview: mock.create }));
vi.mock("./Views", () => ({ LiveView: () => null }));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("collapses a hidden editor host without discarding its portal or hiding other panel types", () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  );
  const subscribe = () => ({ dispose() {} });
  const api = {
    layout: vi.fn(),
    onDidLayoutChange: subscribe,
    onDidActivePanelChange: subscribe,
    onDidRemovePanel: subscribe,
    dispose: vi.fn(),
  };
  mock.create.mockReturnValue(api);
  const dock = {
    sessionId: "s",
    session: {
      views: [
        { id: "a", kind: "editor" },
        { id: "b", kind: "terminal" },
      ],
    },
    attach: vi.fn(),
    capture: vi.fn(),
  } as unknown as DockSession;
  const model = { subscribe: () => vi.fn() } as unknown as WorkspaceModel;
  render(<DockSurface model={model} dock={dock} contextMenu={vi.fn()} />);
  const { createComponent } = mock.create.mock.calls[0][1] as {
    createComponent: (view: { id: string }) => IContentRenderer;
  };
  const dispose = vi.fn();
  let notify!: (event: { isVisible: boolean }) => void;
  const onDidVisibilityChange = vi.fn((listener: typeof notify) => {
    notify = listener;
    return { dispose };
  });
  const params = {
    api: { isVisible: false, onDidVisibilityChange },
  } as unknown as GroupPanelPartInitParameters;
  const editor = createComponent({ id: "a" });
  const terminal = createComponent({ id: "b" });
  act(() => {
    editor.init(params);
    terminal.init(params);
  });
  expect(terminal.element.hidden).toBe(false);
  expect(editor.element.hidden).toBe(true);
  expect(onDidVisibilityChange).toHaveBeenCalledTimes(1);
  notify({ isVisible: true });
  expect(editor.element.hidden).toBe(false);
  notify({ isVisible: false });
  expect(editor.element.hidden).toBe(true);
  editor.dispose?.();
  expect(dispose).toHaveBeenCalledTimes(1);
  expect(createComponent({ id: "a" }).element).toBe(editor.element);
});
