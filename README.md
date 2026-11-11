# Claude Sound

Claude does the sound design inside Premiere Pro. It reads your timeline, finds every moment that needs a sound,
plans them as markers for you to approve, places your own SFX frame-accurately on empty tracks, and checks the mix.
You keep one job: the final listen.

Made by [Himanshu](https://x.com/himanshucuts), a video editor who uses it on client videos.
Unofficial: not made or endorsed by Anthropic.

## What you need

- A Mac with **Premiere Pro** (tested on Premiere Pro 2025). Windows isn't supported yet.
- **Claude Code** on a paid Claude plan (Pro or Max).
- Your own sound effects in a folder on your Mac or a drive. The **Artlist** and **Epidemic Sound** Premiere panels work too: Claude finds their downloads on its own.

## Install (about 10 minutes, once)

Open **Terminal** (press Cmd+Space, type Terminal) and paste these one at a time.

1. Install [Homebrew](https://brew.sh) if you don't have it, then the two helpers Claude Sound uses:
   ```
   brew install ffmpeg uv
   ```
2. Install Claude Code (skip if you have it), then run `claude` once and log in:
   ```
   curl -fsSL https://claude.ai/install.sh | bash
   ```
3. Download Claude Sound and install it:
   ```
   git clone https://github.com/himanshuparmeshwar-wq/claude-sound.git ~/claude-sound
   cd ~/claude-sound && ./install.sh
   ```
   The last lines check your setup. `--` means "not yet" and is fine at this point.
4. Quit and reopen Premiere Pro. Open **Window > Extensions > Claude Sound** and dock the panel next to your Timeline.

## First run: show Claude your sounds

In Finder, right-click your SFX folder, hold **Option**, and click **Copy "…" as Pathname**. Then type this into the
panel's box and paste the path:

> My sound effects are in /Users/you/Music/SFX

Claude adds the folder and tells you how many sounds it found. Add as many folders as you like (music too).
Clear names help a lot: Claude picks sounds by their file and folder names, so `Whooshes/Low whoosh 03.wav`
beats `SFX_03.wav`.

## Use it

Finish the edit first: sound goes last. Save your project. Then type in the panel:

> Sound design 00:01:10:00 to 00:02:00:00. Use tracks A7 to A10.

What happens:

1. Claude reads the timeline and finds the cues: graphics coming in and going out, B-roll cuts, and movement inside
   exported animation renders. It skips talking-head jump cuts.
2. It puts its plan on the Timeline as **orange markers**: the sound, the file, the level and why.
   Delete the markers you don't want.
3. Type **go**. Claude places the sounds on the empty tracks you named, lined up so the hit lands on the frame,
   labelled Mango, in a bin called **Claude Sound**.
4. It renders the section, measures the mix, and turns down anything that jumps over the voice.
5. You listen. Tell it what to change, with timecodes.

More things you can ask:

- *Plan only, don't place anything.*
- *Make every whoosh 3 dB quieter.*
- *Check the mix from 1:10 to 2:00.*
- *What's said between 0:30 and 0:45?* (needs Whisper: `brew install openai-whisper`)
- *Undo the last pass.* (or click **Undo last pass** in the panel)
- Nothing fits a cue? Claude gives you search words for the Artlist or Epidemic panel. Download what you like,
  then say *I just downloaded them, use those.*

It also works from Claude Code in Terminal or VS Code: same tools, same Premiere.

## The rules it follows

Out of the box Claude Sound works to these. Tell it your own rules and yours win.

1. The voice wins. A sound never covers an important word.
2. A sound starts on the first frame something moves, not when it stops.
3. Each sound is lined up by its hit, not by the silence at the start of the file.
4. Slide in = whoosh. Exit = soft swish. Big title = impact. Text pop = pop. Button press = click. Counter = ticks, then a hit. New section = riser into a hit.
5. No more than 2 sounds within 0.3 seconds.
6. No sounds on talking-head jump cuts.
7. Loudest points: impacts -12 dB, whooshes -16, risers -18, swishes, pops and clicks -20. Music sits under the voice.

## Is it safe for my project?

- It never overwrites a clip. If a spot on a track is taken, that sound is skipped and reported.
- It only adds to the audio tracks you name, and it only deletes audio clips when you ask.
- **Undo last pass** removes everything from its last run, markers included.
- The panel only takes orders from your own Mac (127.0.0.1) with a secret key, so websites can't reach it.
- Save before each run anyway, like you would before any plugin.

## If something goes wrong

| You see | Do this |
|---|---|
| No **Claude Sound** under Window > Extensions | Run `./install.sh` again, then quit Premiere completely and reopen it |
| "Premiere is not answering" | Open the Claude Sound panel. It has to be open while Claude works |
| "Port 47823 busy" | The panel is open twice. Close one |
| Claude finds no sounds | Tell it where your SFX folder is (see First run) |
| "Premiere took longer than …" | A dialog is open in Premiere, or it's busy rendering. Close it and ask again |

## Update or remove

Update: `cd ~/claude-sound && git pull && ./install.sh`, then close and reopen the panel.

Remove:
```
claude mcp remove claude-sound -s user
rm "$HOME/Library/Application Support/Adobe/CEP/extensions/com.himanshucuts.claudesound"
rm -r ~/claude-sound ~/.claude-sound
```

## How it works

| Piece | What it does |
|---|---|
| `panel/` | The Premiere panel. It runs a small local bridge so Claude can talk to Premiere, shows what Claude is doing, has Undo, and an Ask box that runs Claude Code with these tools |
| `panel/jsx/host.jsx` | The part that touches Premiere (ExtendScript): reading the timeline, importing, placing, levels, markers, renders |
| `server.py` | The MCP server Claude uses: cue finding, sound search, audio measurement, alignment, mix checks, transcripts |
| `install.sh` | Links the panel into Premiere and registers the server with Claude Code. Safe to re-run |

Tools: `premiere_status`, `get_timeline`, `find_cues`, `look`, `transcribe`, `search_library`, `sound_folders`,
`analyze_audio`, `place_audio`, `set_volume`, `remove_clips`, `add_markers`, `delete_markers`, `check_mix`,
`run_extendscript`.

Claude Sound keeps its notes in `~/.claude-sound/`: your folder list, a log of every pass (for Undo), measurement
caches, and the renders it listens to.

## License

MIT. `panel/js/CSInterface.js` is Adobe's CEP library.
