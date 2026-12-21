import { AuthGate } from "@/components/auth-gate";
import { RunsList } from "@/components/runs-list";

export default function RunsPage() {
  return (
    <AuthGate>
      <RunsList />
    </AuthGate>
  );
}
