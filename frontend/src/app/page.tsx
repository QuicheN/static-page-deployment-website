import { AuthGate } from "@/components/auth-gate";
import { RepoPicker } from "@/components/repo-picker";

export default function Home() {
  return (
    <AuthGate>
      <RepoPicker />
    </AuthGate>
  );
}
