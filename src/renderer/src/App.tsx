import { useCallback, useEffect, useRef, useState } from "react";
import { getExperiment, type Experiment } from "./api";
import { CaseRecord } from "./case/CaseRecord";
import { ExperimentList } from "./experiments/ExperimentList";
import { useRoute } from "./routes";
import { Settings } from "./settings/Settings";
import { StepModels } from "./step1/StepModels";
import { StepSets } from "./step2/StepSets";
import { StepRun } from "./step3/StepRun";
import { EngineBanner } from "./shell/EngineBanner";
import { StepHeader } from "./shell/StepHeader";
import { TopHeader } from "./shell/TopHeader";
import { useEngineState } from "./shell/useEngineState";
import "./styles/app.css";

export default function App() {
  const route = useRoute();
  // Pages ask the engine for data, so they mount only once it is ready (and remount after a restart).
  const ready = useEngineState()?.state === "ready";
  const [experiment, setExperiment] = useState<Experiment | null>(null);

  const seq = useRef(0);
  const expId = route.name === "step" || route.name === "case" ? route.id : null;

  const loadExperiment = useCallback(() => {
    const mine = ++seq.current;
    if (!ready || !expId) return setExperiment(null);
    getExperiment(expId).then((e) => mine === seq.current && setExperiment(e)).catch(() => mine === seq.current && setExperiment(null));
  }, [ready, expId]);

  useEffect(() => {
    loadExperiment();
    return () => { seq.current++; };
  }, [route, loadExperiment]);

  return (
    <div className="shell">
      {route.name === "step" || route.name === "case" ? (
        <StepHeader experimentId={route.id} experimentName={experiment?.name} step={route.name === "case" ? 3 : route.step}
          reachable={experiment?.step ?? 1} />
      ) : (
        <TopHeader route={route} />
      )}
      <EngineBanner />
      {ready && route.name === "settings" && <Settings />}
      {ready && route.name === "experiments" && <ExperimentList />}
      {ready && route.name === "step" && route.step === 1 && <StepModels key={route.id} experimentId={route.id} onChange={loadExperiment} />}
      {ready && route.name === "step" && route.step === 2 && <StepSets key={route.id} experimentId={route.id} />}
      {ready && route.name === "step" && route.step === 3 && <StepRun key={route.id} experimentId={route.id} />}
      {ready && route.name === "case" && <CaseRecord experimentId={route.id} resultId={route.resultId} />}
    </div>
  );
}
