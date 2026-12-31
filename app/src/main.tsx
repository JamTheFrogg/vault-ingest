import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { Popup } from "./Popup";
import { SetupAiScreen } from "./AiEngine";
import { isPopup } from "./shell";
import "./styles.css";
// bundled faces (plan/DESIGN-direction.md section 3), so the installed app looks right offline; all SIL OFL 1.1
import "@fontsource/atkinson-hyperlegible-next/400.css";
import "@fontsource/atkinson-hyperlegible-next/500.css";
import "@fontsource/atkinson-hyperlegible-next/700.css";
import "@fontsource/atkinson-hyperlegible-mono/400.css";
import "@fontsource/atkinson-hyperlegible-mono/500.css";
import "@fontsource/literata/400.css";
import "@fontsource/literata/400-italic.css";
import "@fontsource/literata/700.css";

const popup = isPopup();
// ?view=setup-ai: the AI step of first-run setup on its own, until the onboarding flow embeds it
const setup = new URLSearchParams(location.search).get("view") === "setup-ai";
document.documentElement.classList.toggle("popup-window", popup);
createRoot(document.getElementById("root")!).render(<StrictMode>{popup ? <Popup /> : setup ? <SetupAiScreen /> : <App />}</StrictMode>);
