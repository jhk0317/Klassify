import ko from "../copy/ko";
import { PageHead } from "../ui/PageHead";

/** Placeholder: the review queue is filled in by a later task. */
export function StepReview({ expId }: { expId: string }) {
  return <main className="page" data-exp={expId}><PageHead title={ko.steps[3]} /></main>;
}
