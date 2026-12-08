import { ForgotPassword } from "../link-forms";

/** auth. host /forgot-password: asks for a reset link (always the same answer, whether or not the account exists). */
export default function Page() {
  return <ForgotPassword />;
}
