"use client";

import {
  CanvasSettings,
  CanvasSettingsSection,
  CanvasSettingsSelect,
  CanvasSettingsSlider,
  CanvasSettingsSwitch,
} from "@/components/visualizations/canvases/shared/canvas-toolbar";

import { useHeuristicsRenderSettings, useMiningThresholds } from "./discovery-settings-context";

/**
 * Heuristics-net settings – popover body of the canvas control cluster.
 *
 * The three thresholds are the log's dataset settings (saved on commit, shared by
 * every view of the log); committing one refetches the net (the canvas stays
 * mounted on the previous result, see `HeuristicsTab`). The render options are
 * per-user view state.
 */
export function HeuristicsCanvasSettings() {
  const [heur, setHeur] = useHeuristicsRenderSettings();
  const { thresholds, set: setThresholds, editable, hint } = useMiningThresholds();

  return (
    <CanvasSettings>
      {thresholds && (
        <CanvasSettingsSection title="Thresholds" first>
          <CanvasSettingsSlider
            label="Dependency"
            value={thresholds.dependencyThreshold}
            step={0.05}
            hint={hint}
            disabled={!editable}
            onCommit={(v) => setThresholds({ dependencyThreshold: v })}
          />
          <CanvasSettingsSlider
            label="AND"
            value={thresholds.andThreshold}
            step={0.05}
            hint={hint}
            disabled={!editable}
            onCommit={(v) => setThresholds({ andThreshold: v })}
          />
          <CanvasSettingsSlider
            label="Loop-2"
            value={thresholds.loopTwoThreshold}
            step={0.05}
            hint={hint}
            disabled={!editable}
            onCommit={(v) => setThresholds({ loopTwoThreshold: v })}
          />
        </CanvasSettingsSection>
      )}

      <CanvasSettingsSection title="Render">
        <CanvasSettingsSelect
          label="Edge label"
          value={heur.edgeLabel}
          onChange={(v) => setHeur({ edgeLabel: v })}
          options={[
            { value: "dependency", label: "Dependency" },
            { value: "count", label: "Count" },
            { value: "both", label: "Both" },
          ]}
        />
        <CanvasSettingsSwitch
          label="Hide rare arcs"
          checked={heur.hideRareArcs}
          onChange={(v) => setHeur({ hideRareArcs: v })}
        />
      </CanvasSettingsSection>
    </CanvasSettings>
  );
}
