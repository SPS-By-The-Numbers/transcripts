import { getAuthCode } from "./firebase";
import { validateObj } from "./validation";

// Checks the user_id/auth_code pair that workers send. Returns an error message, or null if valid.
export async function checkAuthCode(params : object | undefined) : Promise<string | null> {
  const errors = validateObj(params ?? {}, 'authCodeParam');
  if (errors.length) {
    return errors.join(', ');
  }

  const { user_id, auth_code } = params as { user_id : string, auth_code : string };
  // Slashes would walk the database path. Empty is not a valid path component.
  if (!/^[\w-]+$/.test(user_id) || auth_code !== await getAuthCode(user_id)) {
    return "invalid auth_code";
  }
  return null;
}
