// Renders every composition to out/<id>.mp4 using the installed Google Chrome.
import {execFileSync} from "node:child_process";
const ids = ["01-Intro-The-platform", "02-Developing-a-new-module", "03-Using-MATE", "04-Outro", "MATE-Demo"];
for (const id of ids) {
  execFileSync("npx", ["remotion", "render", "src/index.ts", id, `out/${id}.mp4`,
    "--browser-executable=/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"], {stdio: "inherit"});
}
