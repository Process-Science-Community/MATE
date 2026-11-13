import React from "react";
import {Composition} from "remotion";
import * as V from "./Videos";
import {Demo, DemoDur} from "./demo/Demo";

const c = (id: string, component: React.FC, durationInFrames: number) => (
  <Composition id={id} component={component} durationInFrames={durationInFrames} fps={V.FPS} width={1920} height={1080} />
);
export const Root: React.FC = () => (
  <>
    {c("01-Intro-The-platform", V.Intro, V.IntroDur)}
    {c("02-Developing-a-new-module", V.Develop, V.DevDur)}
    {c("03-Using-MATE", V.Using, V.UsingDur)}
    {c("04-Outro", V.Outro, V.OutroDur)}
    {c("MATE-Demo", Demo, DemoDur)}
  </>
);
