import { useEffect, useRef, useState } from "react";
import { validateAddress, type AddressResult } from "../lib/address";
import { checkCommunity, cleanCommunity, NAME_RULE, validCommunity, type CommunityCheck } from "../lib/community";
import { useInstanceInfo } from "../lib/info";
import { LnurlPay } from "./LnurlPay";

const EXAMPLE: Record<string, string> = {
  mainnet: "bc1qmefue372ssa4zffa4n0hqadscqp2myg9utwrtr",
  testnet: "tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx",
  testnet4: "tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx",
  regtest: "bcrt1qac9zasaevp62vwnnuylkm3vsy99gxahlm5n0tz",
};

/** ?community=<name> in the page URL sets the community, fixed (a link a community leader can
 * share with their users). An invalid name is ignored: the field stays free. */
function communityFromUrl(): string {
  const c = cleanCommunity(new URLSearchParams(window.location.search).get("community") ?? "");
  return validCommunity(c) ? c : "";
}

/** "Armá tu Lightning Address": paste an address, get <address>@<domain>, or, with a
 * community, <address>@<community>.<domain>. The address is validated locally; the
 * community, by format locally and asking the service whether it exists. */
export function AddressMaker({ withPay = false }: { withPay?: boolean }) {
  const { info } = useInstanceInfo();
  const [raw, setRaw] = useState("");
  const [result, setResult] = useState<AddressResult>({ state: "empty" });
  const [initialCommunity] = useState(communityFromUrl);
  const [communityRaw, setCommunityRaw] = useState(initialCommunity);
  const locked = initialCommunity !== "";
  const [check, setCheck] = useState<CommunityCheck | "checking" | null>(null);
  const [copyLabel, setCopyLabel] = useState("Copiar");
  const outRef = useRef<HTMLOutputElement>(null);
  const seq = useRef(0);

  useEffect(() => {
    const my = ++seq.current;
    validateAddress(raw, info.network).then((r) => {
      if (my === seq.current) setResult(r);
    });
  }, [raw, info.network]);

  const community = cleanCommunity(communityRaw);
  const communityValid = community === "" || validCommunity(community);
  const addr = result.state === "ok" ? result.addr : null;

  // Does the community exist? Only for a valid address and name, debounced; the latest wins.
  const cseq = useRef(0);
  useEffect(() => {
    const my = ++cseq.current;
    if (!addr || !community || !validCommunity(community)) {
      setCheck(null);
      return;
    }
    setCheck("checking");
    const t = setTimeout(() => {
      checkCommunity(addr, community).then((c) => {
        if (my === cseq.current) setCheck(c);
      });
    }, 400);
    return () => clearTimeout(t);
  }, [addr, community]);

  const host = community && communityValid ? `${community}.${info.domain}` : info.domain;
  const usable = addr !== null && communityValid && (!community || check === "ok" || check === "unverified");
  const current = usable ? `${addr}@${host}` : null;
  const shown = result.state === "empty" ? EXAMPLE[info.network] : result.addr;
  const status =
    result.state === "empty"
      ? "Ejemplo. Pegá una dirección de tu cold wallet y se arma sola."
      : result.state === "ok"
        ? `${result.type} · ${info.network} · checksum verificado`
        : result.msg;
  const communityStatus = !community
    ? null
    : !communityValid
      ? { bad: true, msg: `Nombre de comunidad inválido: ${NAME_RULE} caracteres.` }
      : !addr
        ? null
        : check === "ok"
          ? { bad: false, msg: `Comunidad ${community}: los swaps a esta dirección cuentan para ella.` }
          : check === "unknown"
            ? { bad: true, msg: `No existe la comunidad ${community} en esta instancia. Revisá el nombre.` }
            : check === "unverified"
              ? { bad: true, msg: `No pude verificar la comunidad ${community}: revisá que el nombre sea el correcto.` }
              : { bad: false, msg: `Verificando la comunidad ${community}…` };

  async function copy() {
    if (!current) return;
    let ok = false;
    try {
      await navigator.clipboard.writeText(current);
      ok = true;
    } catch {
      const out = outRef.current;
      if (out) {
        const range = document.createRange();
        range.selectNodeContents(out);
        const sel = getSelection();
        sel?.removeAllRanges();
        sel?.addRange(range);
      }
    }
    setCopyLabel(ok ? "Copiada" : "Seleccionada: copiala");
    setTimeout(() => setCopyLabel("Copiar"), 1800);
  }

  return (
    <div className="maker" data-state={result.state}>
      <label className="k" htmlFor="addr-in">
        Armá tu Lightning Address
      </label>
      <input
        id="addr-in"
        type="text"
        autoComplete="off"
        autoCapitalize="off"
        spellCheck={false}
        placeholder={`Pegá una dirección ${EXAMPLE[info.network].slice(0, info.network === "regtest" ? 5 : 3)}… de tu cold wallet`}
        value={raw}
        onChange={(e) => setRaw(e.target.value)}
      />
      <div className="maker-out">
        <output ref={outRef} className={`addr-out${result.state === "empty" ? " is-example" : ""}`} aria-live="polite">
          <span className="on">{shown}</span>
          <span className="at">@</span>
          {community && communityValid && <span className="comm">{community}.</span>}
          <span className="at">{info.domain}</span>
        </output>
        <button type="button" disabled={!current} onClick={copy}>
          {copyLabel}
        </button>
      </div>
      <p className="maker-status">{status}</p>
      {locked ? (
        <div className="maker-comm">
          <p className="maker-comm-fixed">
            Venís por la comunidad <b>{community}</b>
          </p>
          {communityStatus && (
            <p className={`maker-comm-status${communityStatus.bad ? " is-bad" : ""}`}>{communityStatus.msg}</p>
          )}
        </div>
      ) : (
        <details className="maker-comm">
          <summary>¿Venís por una comunidad? (opcional)</summary>
          <input
            id="comm-in"
            type="text"
            autoComplete="off"
            autoCapitalize="off"
            spellCheck={false}
            aria-label="Comunidad"
            placeholder="nombre de la comunidad, p. ej. mi-comunidad"
            value={communityRaw}
            onChange={(e) => setCommunityRaw(e.target.value)}
          />
          {communityStatus && (
            <p className={`maker-comm-status${communityStatus.bad ? " is-bad" : ""}`}>{communityStatus.msg}</p>
          )}
        </details>
      )}
      {withPay && addr && communityValid && (!community || check === "ok") && (
        <LnurlPay key={`${addr} ${community}`} addr={addr} community={community || undefined} />
      )}
    </div>
  );
}
