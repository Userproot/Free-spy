//! Расшифровка речи для бота: звук на входе, текст на выходе.
//!
//! speech <папка с моделями> < звук
//! Звук: 16 кГц, моно, f32 little-endian (ffmpeg -ar 16000 -ac 1 -f f32le). Нет речи: пустой вывод.
//! Это отдельная программа, а не библиотека внутри бота: память освобождается сразу после расшифровки,
//! а сбой модели не роняет бота.
use std::error::Error;
use std::io::{self, Read, Write};
use std::path::Path;

use tinyasr::{Models, Transcription, Word, lid};

const RATE: usize = 16_000;
/// Столько звука читаем за раз. По первой порции определяется язык.
const CHUNK: usize = 30 * RATE;
/// Тишина по краям: без неё теряются записи из одного слова, а в конце появляется лишнее многоточие.
const PADDING: [f32; RATE / 2] = [0.0; RATE / 2];

const DEFAULT_LANG: &str = "ru";
/// На коротких записях русский легко спутать с украинским, поэтому там язык не определяем.
const MIN_LANG_SPEECH: usize = RATE * 5 / 2;
/// Больше для определения языка не нужно, а время уходит.
const MAX_LANG_SPEECH: usize = 10 * RATE;
const MIN_LANG_PROBABILITY: f32 = 0.6;

/// До CHUNK отсчётов со входа, меньше только в конце записи.
fn read_audio(input: &mut impl Read) -> io::Result<Vec<f32>> {
    let mut bytes = Vec::with_capacity(CHUNK * 4);
    input.take(CHUNK as u64 * 4).read_to_end(&mut bytes)?;
    Ok(bytes.chunks_exact(4).map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]])).collect())
}

fn detect_lang(folder: &Path, vad: &Path, audio: &[f32], langs: &[&str]) -> Result<String, Box<dyn Error>> {
    let mut detector = lid::Model::from_file(folder.join("tinylid.bin"))?;
    detector.set_vad(&std::fs::read(vad)?)?;
    let mut speech = detector.speech(audio).unwrap_or_default();
    speech.truncate(MAX_LANG_SPEECH);
    if speech.len() >= MIN_LANG_SPEECH
        && let Some((lang, probability)) = detector.detect(&speech, langs)
        && probability >= MIN_LANG_PROBABILITY
    {
        return Ok(lang);
    }
    Ok(DEFAULT_LANG.to_string())
}

fn append(text: &mut String, words: Vec<Word>) {
    for word in words {
        if !word.join && !text.is_empty() && !text.ends_with('\n') {
            text.push(' ');
        }
        text.push_str(&word.text);
    }
}

fn main() -> Result<(), Box<dyn Error>> {
    let folder = std::env::args().nth(1).ok_or("укажите папку с моделями")?;
    let folder = Path::new(&folder);
    let vad = folder.join("silero_vad.onnx");
    let mut input = io::stdin().lock();

    let mut models = Models::load_file(folder.join("model.tzf"), &vad)?;
    models.set_para_file(Some(&folder.join("tinypar.tpar")))?;
    let mut chunk = read_audio(&mut input)?;
    let lang = detect_lang(folder, &vad, &chunk, &models.langs())?;

    let mut recording = Transcription::new(&models, &lang, 0)?;
    let mut text = String::new();
    recording.push(&PADDING);
    while !chunk.is_empty() {
        recording.push(&chunk);
        for words in recording.by_ref() {
            append(&mut text, words);
        }
        chunk = read_audio(&mut input)?;
    }
    recording.push(&PADDING);
    recording.finish();
    for words in recording.by_ref() {
        append(&mut text, words);
    }
    io::stdout().write_all(text.trim().as_bytes())?;
    Ok(())
}
