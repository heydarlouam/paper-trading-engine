import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./index.css";

// The colour-vision preference is applied before the first paint, so a viewer who
// chose the safe palette never sees a frame of the other one.
try {
  const stored = localStorage.getItem("tengine.cvd");
  document.documentElement.setAttribute("data-cvd", stored === "safe" ? "safe" : "default");
} catch {
  document.documentElement.setAttribute("data-cvd", "default");
}

const host = document.getElementById("root");
if (!host) throw new Error("#root is missing from index.html");

createRoot(host).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
