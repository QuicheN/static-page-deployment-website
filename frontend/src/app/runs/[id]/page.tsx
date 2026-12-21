import { AuthGate } from "@/components/auth-gate";
import { RunView } from "@/components/run/run-view";

export default function RunPage() {
  return (
    <AuthGate>
      <RunView />
    </AuthGate>
  );
}
