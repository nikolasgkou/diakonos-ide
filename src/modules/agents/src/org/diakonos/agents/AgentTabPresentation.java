package org.diakonos.agents;

/** Presentation only: internal branch synchronization remains visible in the native tooltip. */
public final class AgentTabPresentation {
  private AgentTabPresentation() {}

  public static String title(String agent, String phase, String deferral) {
    String detail = deferral.isEmpty() || deferral.equals("waiting for agent done before branch update")
      ? "" : " · " + deferral;
    return agent + " · " + phase + detail;
  }
}
