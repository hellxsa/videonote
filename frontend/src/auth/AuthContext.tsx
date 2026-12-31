/** Auth session context: token in localStorage, 401 -> /login. */
import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

import { login as apiLogin, logout as apiLogout, storedEmail } from "../api/auth";
import { clearToken, getToken, setUnauthorizedHandler } from "../api/client";

interface AuthContextValue {
  token: string | null;
  email: string | null;
  login: (email: string, password: string) => Promise<void>;
  logout: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [token, setTokenState] = useState<string | null>(() => getToken());
  const [email, setEmail] = useState<string | null>(() => storedEmail());
  const navigate = useNavigate();

  // Any 401 from the API means the session is gone: clear and go to /login.
  useEffect(() => {
    setUnauthorizedHandler(() => {
      clearToken();
      setTokenState(null);
      setEmail(null);
      navigate("/login", { replace: true });
    });
    return () => setUnauthorizedHandler(null);
  }, [navigate]);

  const login = useCallback(async (nextEmail: string, password: string) => {
    await apiLogin(nextEmail, password);
    setTokenState(getToken());
    setEmail(storedEmail());
  }, []);

  const logout = useCallback(() => {
    apiLogout();
    setTokenState(null);
    setEmail(null);
    navigate("/login", { replace: true });
  }, [navigate]);

  const value = useMemo(
    () => ({ token, email, login, logout }),
    [token, email, login, logout],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}