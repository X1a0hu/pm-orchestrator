import { memo } from "react";

export type BotMood = "idle" | "working" | "waiting" | "ok" | "alert";
interface BotAvatarProps {
  roleId: string;
  instanceId?: string;
  size?: number;
  mood?: BotMood;
}

// Each portrait is drawn on the same 64-unit grid. The silhouettes stay distinct
// in a 20px transcript by sharing only the eyes and the expression.
const animals = {
  orca: {
    sky: "#90d6ff", coat: "#203555",
    drawing: <>
      <path d="M8 66Q4 50 7 34Q9 17 24 14Q25 6 38 3Q41 3 39 7Q37 11 40 15Q55 20 57 35Q60 53 55 66"/>
      <path d="M12 29Q16 17 30 17" fill="none" stroke="#43648b" strokeWidth="2.7" strokeLinecap="round"/>
      <path d="M14 21Q10 13 4 15Q1 20 14 21M16 16Q10 9 14 6Q20 4 16 16" fill="#effcff"/>
      <path d="M7 48C14 51 14 43 17 37C21 30 27 36 32 36C38 36 43 30 47 37C50 43 51 51 57 48L54 67H10Z" fill="#fffdf5"/>
      <path d="M12 36Q12 25 21 26Q24 28 19 32Q16 36 12 36M52 36Q52 25 43 26Q40 28 45 32Q48 36 52 36" fill="#fffdf5"/>
      <path d="M7 44Q23 52 19 60Q16 65 8 57M57 44Q41 52 45 60Q48 65 56 57" fill="#294367"/>
    </>,
  },
  cat: {
    sky: "#a6dfef", coat: "#ffb34b",
    drawing: <>
      <path d="M9 33L8 13Q8 7 13 10L25 19Q32 17 39 19L51 10Q56 7 56 13L55 33Q64 46 55 56L53 66H11L9 56Q0 46 9 33"/>
      <path d="M12 15L20 21L12 27M52 15L44 21L52 27" fill="#f38169"/>
      <path d="M24 19Q26 29 29 18L35 18Q38 29 40 19M6 37L15 40L5 42M58 37L49 40L59 42" fill="#cd702d"/>
      <path d="M14 66Q13 49 27 44Q32 41 37 44Q51 49 50 66" fill="#fff1d5"/>
      <path d="M4 47L12 48M5 52L12 51M60 47L52 48M59 52L52 51" stroke="#94492f" strokeWidth="1.7" strokeLinecap="round"/>
    </>,
  },
  owl: {
    sky: "#b6d8ff", coat: "#7264a3",
    drawing: <>
      <path d="M8 32Q4 22 8 11Q13 17 22 17Q32 14 42 17Q51 17 56 11Q60 22 56 32Q63 55 55 66H9Q1 55 8 32"/>
      <path d="M12 66Q15 41 32 42Q49 41 52 66" fill="#c6b7e8"/>
      <g fill="#fffae6"><circle cx="21" cy="37" r="13"/><circle cx="43" cy="37" r="13"/></g>
      <path d="M27 44L32 41L37 44L32 49" fill="#f6a936"/>
      <path d="M21 55l3 2 3-2m10 0 3 2 3-2m-14 5 3 2 3-2" fill="none" stroke="#8876b1" strokeWidth="2" strokeLinecap="round"/>
    </>,
  },
  rabbit: {
    sky: "#ffc7d9", coat: "#fff8ee",
    drawing: <>
      <path d="M10 66Q0 38 17 27C1 1 23-9 28 23Q32 22 36 23C42-10 61 2 47 27Q64 38 54 66"/>
      <path d="M22 24Q15 7 19 8Q22 8 25 23M42 24Q49 7 45 8Q42 8 39 23" fill="#f7a9b4"/>
      <path d="M10 59Q32 52 54 59L55 66H9" fill="#de759d"/>
      <path d="M27 55L32 59L37 55M36 57L44 66" stroke="#b34a74" strokeWidth="2.5" fill="none"/>
      <path d="M44 26Q40 17 48 22Q55 16 54 26Q48 29 44 26" fill="#e66c94"/>
    </>,
  },
  frog: {
    sky: "#ffe29b", coat: "#61c599",
    drawing: <>
      <path d="M8 66Q1 46 9 37C2 16 23 11 30 24H34C41 11 62 16 55 37Q63 46 56 66"/>
      <g fill="#fbffdf"><circle cx="20" cy="32" r="9"/><circle cx="44" cy="32" r="9"/></g>
      <path d="M12 66Q12 50 32 50Q52 50 52 66" fill="#e8f6bd"/>
      <path d="M28 15Q25 8 33 7Q41 9 35 14Q34 10 28 15" fill="#4ea97a"/>
    </>,
  },
  fox: {
    sky: "#b2e3d9", coat: "#ef8152",
    drawing: <>
      <path d="M10 66L12 54Q4 51 1 43L9 33L8 9Q9 3 24 20Q32 17 40 20Q55 3 56 9L55 33L63 43Q60 51 52 54L54 66"/>
      <path d="M12 15L21 24L12 29M52 15L43 24L52 29" fill="#743645"/>
      <path d="M4 41Q17 34 32 45Q47 34 60 41Q58 52 46 55L48 66H16L18 55Q6 52 4 41" fill="#fff4d8"/>
    </>,
  },
  bear: {
    sky: "#c7e4ff", coat: "#ab735b",
    drawing: <>
      <circle cx="15" cy="22" r="11"/><circle cx="49" cy="22" r="11"/>
      <g fill="#673f42"><circle cx="15" cy="22" r="6"/><circle cx="49" cy="22" r="6"/></g>
      <path d="M10 66Q2 50 8 34C11 12 53 12 56 34Q62 50 54 66"/>
      <ellipse cx="32" cy="46" rx="11" ry="9" fill="#ffe7c4"/>
      <path d="M7 55Q32 62 57 55L56 66H8" fill="#376695"/>
    </>,
  },
  penguin: {
    sky: "#cfc6ff", coat: "#33566d",
    drawing: <>
      <path d="M7 66C-1 34 10 15 27 15Q24 9 31 11Q40 6 38 15C54 17 65 35 57 66Z"/>
      <path d="M13 66Q18 54 12 47C3 30 26 21 32 35C38 21 61 30 52 47Q46 54 51 66Z" fill="#fff9eb"/>
      <path d="M27 45Q32 40 37 45L32 49Z" fill="#ffad46"/>
      <path d="M7 53Q32 60 57 53L56 59Q32 65 8 59Z" fill="#f07361"/>
      <path d="M40 58L43 66H50L47 57" fill="#d95345"/>
    </>,
  },
  seal: {
    sky: "#b0e6f3", coat: "#8097bf",
    drawing: <>
      <path d="M7 66C-4-2 68-2 57 66"/>
      <path d="M12 66C10 34 16 27 32 34C48 27 54 34 52 66" fill="#f3f9ff"/>
      <path d="M24 22Q32 17 40 22L39 12H25Z" fill="#386397"/>
      <path d="M6 46L14 47M6 51L14 50M58 46L50 47M58 51L50 50" stroke="#404c6b" strokeWidth="1.8" strokeLinecap="round"/>
    </>,
  },
} as const;

type Animal = keyof typeof animals;
const roles: Record<string, Animal> = {
  pm: "orca", architect: "owl", review: "owl", implementer: "cat", ui: "rabbit", qa: "frog",
  security: "bear", devops: "seal", docs: "fox", backend: "penguin", frontend: "cat",
};

function animalFor(role: string, instance: string): Animal {
  if (role === "implementer" && instance.toLowerCase().includes("back")) return "penguin";
  return Object.hasOwn(roles, role) ? roles[role] : "seal";
}

function Expression({ animal, mood, small }: {animal: Animal; mood: BotMood; small: boolean}) {
  const y = animal === "frog" ? 33 : animal === "owl" ? 37 : 40;
  const gap = animal === "frog" ? 12 : animal === "orca" ? 9 : 10;
  const nose = ["cat", "bear", "fox", "rabbit", "seal"].includes(animal);
  return <g fill="#172435" strokeLinecap="round">
    <g className="bot-eyes">
      {[-gap, gap].map(x => <g key={x} transform={"translate(" + (32 + x) + " " + y + ")"}>
        {mood === "ok" ? <path d="M-3 0Q0-5 3 0" stroke="#172435" strokeWidth="2.5" fill="none"/> : <>
          <ellipse rx={small ? 3.5 : 2.7} ry={small ? 4 : 3.5}/>
          {!small && <circle cx="-.8" cy="-1.4" r=".9" fill="white"/>}
        </>}
      </g>)}
    </g>
    {!small && <>
      <g fill="#f08787" opacity=".67"><ellipse cx="17" cy="45" rx="3.3" ry="1.9"/><ellipse cx="47" cy="45" rx="3.3" ry="1.9"/></g>
      {animal !== "owl" && animal !== "penguin" && (mood === "waiting" ? <ellipse cx="32" cy="45" rx="2" ry="2.6"/> :
        mood === "alert" ? <path d="M29 47Q32 43 35 47" stroke="#172435" strokeWidth="2" fill="none"/> :
        nose ? <><path d="M29 43Q32 41.8 35 43Q32 49 29 43"/><path d="M27 47Q30 50 32 46Q34 50 37 47" fill="none" stroke="#172435" strokeWidth="1.5"/></> :
        <path d="M28 44Q32 49 36 44" fill="none" stroke="#172435" strokeWidth="2.2"/>)}
    </>}
  </g>;
}

export const BotAvatar = memo(function BotAvatar({ roleId, instanceId = "", size = 36, mood = "idle" }: BotAvatarProps) {
  const animal = animalFor(roleId, instanceId);
  const {sky, coat, drawing} = animals[animal];
  return <span className="bot-avatar" data-mood={mood} data-portrait={animal}
    style={{width: size, height: size}} aria-hidden="true">
    <svg viewBox="0 0 64 64" width={size} height={size} fill={sky}>
      <rect width="64" height="64"/>
      {size > 20 && <path d="M0 46Q16 38 32 45T64 43V64H0Z" fill="#fff" opacity=".25"/>}
      <g className="bot-face" fill={coat}>{drawing}<Expression animal={animal} mood={mood} small={size <= 20}/></g>
    </svg>
    {mood !== "idle" && <span className={"bot-presence-badge bot-presence-badge--" + mood}/>}
  </span>;
});

export function TeamPortrait() {
  return <div className="team-portrait" aria-hidden="true">
    <BotAvatar roleId="implementer" size={54}/>
    <BotAvatar roleId="pm" size={78}/>
    <BotAvatar roleId="ui" size={54}/>
    <svg viewBox="0 0 238 94" fill="currentColor">
      <path d="M35 6q1 9 9 10-8 1-9 10-1-9-9-10 8-1 9-10M223 44q1 7 7 8-6 1-7 8-1-7-7-8 6-1 7-8"/>
      <path d="M186 1q1 7 7 8-6 1-7 8-1-7-7-8 6-1 7-8M14 57q1 5 6 6-5 1-6 6-1-5-6-6 5-1 6-6" fill="#f4b655"/>
    </svg>
  </div>;
}
