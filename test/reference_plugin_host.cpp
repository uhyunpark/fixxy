#include <juce_audio_formats/juce_audio_formats.h>
#include <juce_audio_processors/juce_audio_processors.h>
#include <juce_events/juce_events.h>

#if JUCE_MAC
#include <CoreFoundation/CoreFoundation.h>
#endif

#include <algorithm>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <limits>
#include <optional>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace
{
constexpr int defaultBlockSize = 512;
constexpr int defaultTimeoutSeconds = 30;

struct HostError final : std::runtime_error
{
    using std::runtime_error::runtime_error;
};

std::string utf8 (const juce::String& text)
{
    return text.toStdString();
}

juce::var makeObject()
{
    return juce::var (new juce::DynamicObject());
}

void set (juce::var& object, const juce::Identifier& key, juce::var value)
{
    object.getDynamicObject()->setProperty (key, std::move (value));
}

juce::String parameterId (const juce::AudioProcessorParameter& parameter)
{
    if (const auto* hosted = dynamic_cast<const juce::HostedAudioProcessorParameter*> (&parameter))
        return hosted->getParameterID();

    return {};
}

class PluginLoader final
{
public:
    PluginLoader()
    {
        juce::addDefaultFormatsToManager (manager);
    }

    juce::PluginDescription scan (const juce::String& path)
    {
        std::cerr << "ReferencePluginHost: scanning " << utf8 (path) << '\n';
        juce::OwnedArray<juce::PluginDescription> found;
        juce::StringArray attempted;

        for (auto* format : manager.getFormats())
        {
            if (! format->fileMightContainThisPluginType (path))
                continue;

            attempted.add (format->getName());
            format->findAllTypesForFile (found, path);
        }

        if (found.isEmpty())
            throw HostError ("No plug-in type found at '" + utf8 (path)
                             + "' (formats tried: " + utf8 (attempted.joinIntoString (", ")) + ")");

        std::cerr << "ReferencePluginHost: found " << utf8 (found.getFirst()->name) << '\n';
        return *found.getFirst();
    }

    std::unique_ptr<juce::AudioPluginInstance> instantiate (const juce::PluginDescription& description,
                                                            double sampleRate,
                                                            int blockSize)
    {
        std::cerr << "ReferencePluginHost: instantiating at " << sampleRate << " Hz\n";
        juce::String error;
        std::unique_ptr<juce::AudioPluginInstance> instance;
        bool completed = false;
        manager.createPluginInstanceAsync (
            description, sampleRate, blockSize,
            [&instance, &error, &completed] (std::unique_ptr<juce::AudioPluginInstance> created,
                                             const juce::String& message)
            {
                instance = std::move (created);
                error = message;
                completed = true;
#if ! JUCE_MAC
                juce::MessageManager::getInstance()->stopDispatchLoop();
#endif
            });

#if JUCE_MAC
        while (! completed)
            CFRunLoopRunInMode (kCFRunLoopDefaultMode, 0.01, true);
#else
        juce::MessageManager::getInstance()->runDispatchLoop();
#endif
        if (! completed)
            throw HostError ("Plug-in creation event loop exited without a result");

        if (instance == nullptr)
            throw HostError ("Plug-in instantiation failed: " + utf8 (error));

        std::cerr << "ReferencePluginHost: instantiated at " << sampleRate << " Hz\n";
        return instance;
    }

private:
    juce::AudioPluginFormatManager manager;
};

juce::var inspectParameter (const juce::AudioProcessorParameter& parameter, int index)
{
    auto result = makeObject();
    const auto defaultValue = parameter.getDefaultValue();
    const auto numSteps = parameter.getNumSteps();

    set (result, "index", index);
    set (result, "id", parameterId (parameter));
    set (result, "name", parameter.getName (1024));
    set (result, "label", parameter.getLabel());
    set (result, "normalized_min", 0.0);
    set (result, "normalized_max", 1.0);
    set (result, "default_normalized", static_cast<double> (defaultValue));
    set (result, "default_text", parameter.getText (defaultValue, 1024));
    set (result, "min_text", parameter.getText (0.0f, 1024));
    set (result, "max_text", parameter.getText (1.0f, 1024));
    set (result, "num_steps", numSteps);
    set (result, "is_discrete", parameter.isDiscrete());
    set (result, "is_boolean", parameter.isBoolean());
    set (result, "is_automatable", parameter.isAutomatable());
    set (result, "is_meta", parameter.isMetaParameter());

    if (parameter.isDiscrete() && numSteps > 1 && numSteps <= 128)
    {
        juce::Array<juce::var> values;
        values.ensureStorageAllocated (numSteps);
        for (int step = 0; step < numSteps; ++step)
        {
            const auto normalized = static_cast<float> (step) / static_cast<float> (numSteps - 1);
            auto value = makeObject();
            set (value, "normalized", static_cast<double> (normalized));
            set (value, "text", parameter.getText (normalized, 1024));
            values.add (std::move (value));
        }
        set (result, "values", std::move (values));
    }

    return result;
}

juce::var inspectPreparedInstance (juce::AudioPluginInstance& instance,
                                   double sampleRate,
                                   int blockSize,
                                   bool includeParameters)
{
    instance.setNonRealtime (true);
    instance.setPlayHead (nullptr);
    instance.setRateAndBufferSizeDetails (sampleRate, blockSize);
    instance.prepareToPlay (sampleRate, blockSize);

    const auto channels = juce::jmax (1, juce::jmax (instance.getTotalNumInputChannels(),
                                                     instance.getTotalNumOutputChannels()));
    juce::AudioBuffer<float> silence (channels, blockSize);
    silence.clear();
    juce::MidiBuffer midi;
    instance.processBlock (silence, midi);

    bool finite = true;
    for (int channel = 0; channel < silence.getNumChannels(); ++channel)
        for (int sample = 0; sample < silence.getNumSamples(); ++sample)
            finite = finite && std::isfinite (silence.getSample (channel, sample));

    auto result = makeObject();
    set (result, "sample_rate", sampleRate);
    set (result, "block_size", blockSize);
    set (result, "latency_samples", instance.getLatencySamples());
    set (result, "silence_process_finite", finite);

    if (includeParameters)
    {
        juce::Array<juce::var> parameters;
        const auto& source = instance.getParameters();
        parameters.ensureStorageAllocated (source.size());
        for (int index = 0; index < source.size(); ++index)
            parameters.add (inspectParameter (*source[index], index));
        set (result, "parameters", std::move (parameters));
    }

    instance.releaseResources();
    return result;
}

juce::var inspectPlugin (PluginLoader& loader, const juce::String& path, int blockSize)
{
    const auto description = loader.scan (path);
    auto result = makeObject();
    set (result, "path", path);
    set (result, "name", description.name);
    set (result, "descriptive_name", description.descriptiveName);
    set (result, "manufacturer", description.manufacturerName);
    set (result, "version", description.version);
    set (result, "format", description.pluginFormatName);
    set (result, "category", description.category);
    set (result, "identifier", description.createIdentifierString());
    set (result, "licensing", "The public plug-in host API exposes no licence status. Successful load and finite headless processing are reported, but cannot prove an unrestricted licence.");
    set (result, "transport", "disabled (AudioPlayHead is null)");

    juce::Array<juce::var> preparations;
    auto instance = loader.instantiate (description, 44100.0, blockSize);
    for (const auto sampleRate : { 44100.0, 48000.0 })
    {
        if (preparations.isEmpty())
        {
            set (result, "input_channels", instance->getTotalNumInputChannels());
            set (result, "output_channels", instance->getTotalNumOutputChannels());
            set (result, "has_editor", instance->hasEditor());
        }
        preparations.add (inspectPreparedInstance (*instance, sampleRate, blockSize,
                                                   preparations.isEmpty()));
    }
    set (result, "preparations", std::move (preparations));
    return result;
}

juce::String normalizedKey (juce::String text)
{
    text = text.toLowerCase();
    juce::String result;
    for (const auto character : text)
        if (juce::CharacterFunctions::isLetterOrDigit (character))
            result += character;
    return result;
}

juce::AudioProcessorParameter* findParameter (juce::AudioPluginInstance& instance,
                                              const juce::String& requested)
{
    juce::Array<juce::AudioProcessorParameter*> exact;
    juce::Array<juce::AudioProcessorParameter*> normalized;
    const auto wantedNormalized = normalizedKey (requested);

    for (auto* parameter : instance.getParameters())
    {
        const auto id = parameterId (*parameter);
        const auto name = parameter->getName (1024);
        if (id == requested || name.equalsIgnoreCase (requested))
            exact.add (parameter);
        else if (normalizedKey (id) == wantedNormalized || normalizedKey (name) == wantedNormalized)
            normalized.add (parameter);
    }

    const auto& matches = exact.isEmpty() ? normalized : exact;
    if (matches.isEmpty())
        throw HostError ("No parameter matches '" + utf8 (requested) + "'");
    if (matches.size() != 1)
        throw HostError ("Ambiguous parameter key '" + utf8 (requested) + "'");
    return matches.getFirst();
}

struct ParameterSetting
{
    juce::String key;
    float normalizedValue = 0.0f;
};

struct RenderOptions
{
    juce::String pluginPath;
    juce::File inputFile;
    juce::File outputFile;
    int blockSize = defaultBlockSize;
    double tailSeconds = 0.0;
    bool trimLatency = false;
    bool overwrite = false;
    std::vector<ParameterSetting> settings;
};

bool filesReferToSameLocation (const juce::File& lhs, const juce::File& rhs)
{
    if (lhs == rhs)
        return true;

    if (! lhs.exists() || ! rhs.exists())
        return false;

    std::error_code error;
    const auto same = std::filesystem::equivalent (
        std::filesystem::path (lhs.getFullPathName().toStdString()),
        std::filesystem::path (rhs.getFullPathName().toStdString()), error);
    return ! error && same;
}

ParameterSetting parseSetting (const juce::String& specification)
{
    const auto separator = specification.lastIndexOfChar ('=');
    if (separator <= 0 || separator == specification.length() - 1)
        throw HostError ("Parameter setting must be KEY=NORMALIZED: " + utf8 (specification));

    const auto key = specification.substring (0, separator).trim();
    const auto valueText = specification.substring (separator + 1).trim();
    double value = 0.0;
    try
    {
        std::size_t parsed = 0;
        const auto utf8Value = valueText.toStdString();
        value = std::stod (utf8Value, &parsed);
        if (parsed != utf8Value.size())
            throw HostError ("Invalid normalized parameter value: " + utf8 (specification));
    }
    catch (const std::invalid_argument&)
    {
        throw HostError ("Invalid normalized parameter value: " + utf8 (specification));
    }
    catch (const std::out_of_range&)
    {
        throw HostError ("Normalized parameter value is out of range: " + utf8 (specification));
    }
    if (! std::isfinite (value) || value < 0.0 || value > 1.0)
        throw HostError ("Normalized parameter value must be in [0, 1]: " + utf8 (specification));

    return { key, static_cast<float> (value) };
}

juce::var renderPlugin (PluginLoader& loader, const RenderOptions& options)
{
    if (filesReferToSameLocation (options.inputFile, options.outputFile))
        throw HostError ("Input and output must refer to different files");
    if (options.outputFile.exists() && ! options.overwrite)
        throw HostError ("Output already exists; pass --overwrite to replace it safely: "
                         + utf8 (options.outputFile.getFullPathName()));
    if (! options.outputFile.getParentDirectory().createDirectory())
        throw HostError ("Cannot create output directory: "
                         + utf8 (options.outputFile.getParentDirectory().getFullPathName()));

    juce::AudioFormatManager audioFormats;
    audioFormats.registerBasicFormats();
    std::unique_ptr<juce::AudioFormatReader> reader (audioFormats.createReaderFor (options.inputFile));
    if (reader == nullptr)
        throw HostError ("Cannot read input audio: " + utf8 (options.inputFile.getFullPathName()));
    if (reader->lengthInSamples < 0)
        throw HostError ("Input audio has an invalid length");

    const auto description = loader.scan (options.pluginPath);
    auto instance = loader.instantiate (description, reader->sampleRate, options.blockSize);
    const auto inputChannels = instance->getTotalNumInputChannels();
    const auto outputChannels = instance->getTotalNumOutputChannels();
    if (inputChannels <= 0 || outputChannels <= 0)
        throw HostError ("Only audio effects with input and output channels are supported");
    if (static_cast<int> (reader->numChannels) != inputChannels || inputChannels != outputChannels)
        throw HostError ("WAV channels must equal the plug-in's input/output channels (WAV "
                         + std::to_string (reader->numChannels) + ", plug-in "
                         + std::to_string (inputChannels) + " in/" + std::to_string (outputChannels)
                         + " out)");

    juce::Array<juce::var> appliedSettings;
    for (const auto& setting : options.settings)
    {
        auto* parameter = findParameter (*instance, setting.key);
        parameter->setValueNotifyingHost (setting.normalizedValue);

        auto applied = makeObject();
        set (applied, "requested_key", setting.key);
        set (applied, "id", parameterId (*parameter));
        set (applied, "name", parameter->getName (1024));
        set (applied, "normalized", static_cast<double> (parameter->getValue()));
        set (applied, "text", parameter->getCurrentValueAsText());
        appliedSettings.add (std::move (applied));
    }

    instance->setNonRealtime (true);
    instance->setPlayHead (nullptr);
    instance->setRateAndBufferSizeDetails (reader->sampleRate, options.blockSize);
    instance->prepareToPlay (reader->sampleRate, options.blockSize);
    const auto latencySamples = instance->getLatencySamples();

    const auto tailSamples = static_cast<juce::int64> (
        std::ceil (options.tailSeconds * reader->sampleRate));
    const auto trimSamples = options.trimLatency ? static_cast<juce::int64> (latencySamples) : 0;
    const auto framesToProcess = reader->lengthInSamples + tailSamples + trimSamples;
    const auto expectedOutputFrames = framesToProcess - trimSamples;

    juce::TemporaryFile temporaryOutput (options.outputFile);
    std::unique_ptr<juce::OutputStream> outputStream = temporaryOutput.getFile().createOutputStream();
    if (outputStream == nullptr)
        throw HostError ("Cannot open output audio: " + utf8 (options.outputFile.getFullPathName()));

    juce::WavAudioFormat wav;
    const auto writerOptions = juce::AudioFormatWriterOptions()
        .withSampleRate (reader->sampleRate)
        .withNumChannels (outputChannels)
        .withBitsPerSample (32)
        .withSampleFormat (juce::AudioFormatWriterOptions::SampleFormat::floatingPoint);
    auto writer = wav.createWriterFor (outputStream, writerOptions);
    if (writer == nullptr)
        throw HostError ("Cannot create 32-bit float WAV writer");

    juce::AudioBuffer<float> buffer (outputChannels, options.blockSize);
    juce::MidiBuffer midi;
    juce::int64 processed = 0;
    juce::int64 written = 0;
    while (processed < framesToProcess)
    {
        const auto block = static_cast<int> (
            juce::jmin<juce::int64> (options.blockSize, framesToProcess - processed));
        buffer.setSize (outputChannels, block, false, false, true);
        buffer.clear();

        if (processed < reader->lengthInSamples)
        {
            const auto readable = static_cast<int> (juce::jmin<juce::int64> (
                block, reader->lengthInSamples - processed));
            if (! reader->read (&buffer, 0, readable, processed, true, true))
                throw HostError ("Failed while reading input audio");
        }

        midi.clear();
        instance->processBlock (buffer, midi);

        const auto skip = static_cast<int> (juce::jlimit<juce::int64> (
            0, block, trimSamples - processed));
        const auto samplesToWrite = block - skip;
        if (samplesToWrite > 0
            && ! writer->writeFromAudioSampleBuffer (buffer, skip, samplesToWrite))
            throw HostError ("Failed while writing output audio");
        written += samplesToWrite;
        processed += block;
    }

    instance->releaseResources();
    writer.reset();

    if (written != expectedOutputFrames)
        throw HostError ("Internal output-length mismatch");
    if (! temporaryOutput.overwriteTargetFileWithTemporary())
        throw HostError ("Completed render could not replace output: "
                         + utf8 (options.outputFile.getFullPathName()));

    auto result = makeObject();
    set (result, "plugin", description.name);
    set (result, "plugin_path", options.pluginPath);
    set (result, "input", options.inputFile.getFullPathName());
    set (result, "output", options.outputFile.getFullPathName());
    set (result, "sample_rate", reader->sampleRate);
    set (result, "channels", outputChannels);
    set (result, "input_frames", static_cast<double> (reader->lengthInSamples));
    set (result, "output_frames", static_cast<double> (written));
    set (result, "block_size", options.blockSize);
    set (result, "reported_latency_samples", latencySamples);
    set (result, "latency_trimmed", options.trimLatency);
    set (result, "tail_seconds", options.tailSeconds);
    set (result, "tail_samples", static_cast<double> (tailSamples));
    set (result, "transport", "disabled (AudioPlayHead is null)");
    set (result, "applied_settings", std::move (appliedSettings));
    return result;
}

class ProcessWatchdog final
{
    using Clock = std::chrono::steady_clock;

public:
    explicit ProcessWatchdog (int timeoutSeconds)
        : deadline (Clock::now() + std::chrono::seconds (timeoutSeconds)),
          worker ([this]
          {
              std::unique_lock lock (mutex);
              while (! finished)
              {
                  if (condition.wait_until (lock, deadline) == std::cv_status::timeout
                      && ! finished && Clock::now() >= deadline)
                  {
                      std::cerr << "ReferencePluginHost: timed out (plug-in scan/load/process may be blocked)\n";
                      std::_Exit (124);
                  }
              }
          })
    {
    }

    // Batch mode restarts the deadline for every job / stage, so a long job list
    // is bounded per step rather than per process.
    void pet (int timeoutSeconds)
    {
        {
            std::lock_guard lock (mutex);
            deadline = Clock::now() + std::chrono::seconds (timeoutSeconds);
        }
        condition.notify_one();
    }

    ~ProcessWatchdog()
    {
        {
            std::lock_guard lock (mutex);
            finished = true;
        }
        condition.notify_one();
        worker.join();
    }

private:
    std::mutex mutex;
    std::condition_variable condition;
    bool finished = false;
    Clock::time_point deadline;
    std::thread worker;
};

// ===========================================================================
// Black-box measurement mode (Pro-Q 4 kit; see docs/proq4-measurement-procedure.md)
//   --dump-params PLUGIN OUT.json   parameter table with display text at sample points
//   --batch JOBS.json [options]     one plug-in instance, many (settings -> WAV) jobs
// ===========================================================================

void pumpEvents (int milliseconds)
{
#if JUCE_MAC
    CFRunLoopRunInMode (kCFRunLoopDefaultMode, milliseconds / 1000.0, false);
#else
    juce::MessageManager::getInstance()->runDispatchLoopUntil (milliseconds);
#endif
}

// First number in a displayed parameter string. "1.25 kHz" -> 1250 when unit is Hz.
// Returns nullopt for non-numeric text ("Brickwall", "Off", "-inf dB").
std::optional<double> parseDisplayedNumber (const juce::String& text, const juce::String& unit)
{
    const auto s = text.trim();
    const auto length = s.length();
    int i = 0;
    while (i < length && ! (juce::CharacterFunctions::isDigit (s[i])
                            || ((s[i] == '-' || s[i] == '+' || s[i] == '.') && i + 1 < length
                                && (juce::CharacterFunctions::isDigit (s[i + 1]) || s[i + 1] == '.'))))
        ++i;
    if (i >= length)
        return std::nullopt;
    int j = i + 1;
    while (j < length && (juce::CharacterFunctions::isDigit (s[j]) || s[j] == '.'))
        ++j;
    const auto token = s.substring (i, j);
    if (! token.containsAnyOf ("0123456789"))
        return std::nullopt;
    // "-inf"-style text never reaches here (no digits). Reject "e" suffix surprises.
    double value = token.getDoubleValue();
    if (unit.equalsIgnoreCase ("Hz"))
    {
        const auto rest = s.substring (j).trimStart();
        if (rest.isNotEmpty() && (rest[0] == 'k' || rest[0] == 'K'))
            value *= 1000.0;
    }
    return value;
}

struct ValueSearch
{
    float normalized = 0.0f;
    double achieved = std::numeric_limits<double>::quiet_NaN();
    juce::String text;
    bool found = false;
};

// Find the normalized value whose DISPLAYED number is closest to `target`.
// Coarse scan of the whole range, then bisection inside the bracketing cells.
// Works for any monotone numeric display; non-numeric end values (Brickwall) are skipped.
ValueSearch searchReal (juce::AudioProcessorParameter& parameter, double target, const juce::String& unit)
{
    constexpr int cells = 1024;
    std::vector<std::optional<double>> grid (static_cast<std::size_t> (cells) + 1);
    ValueSearch best;
    double bestDiff = std::numeric_limits<double>::infinity();

    const auto consider = [&] (float x, double v)
    {
        const auto d = std::abs (v - target);
        if (d < bestDiff)
        {
            bestDiff = d;
            best.normalized = x;
            best.achieved = v;
            best.found = true;
        }
    };

    for (int i = 0; i <= cells; ++i)
    {
        const auto x = static_cast<float> (i) / static_cast<float> (cells);
        grid[static_cast<std::size_t> (i)] = parseDisplayedNumber (parameter.getText (x, 1024), unit);
        if (grid[static_cast<std::size_t> (i)])
            consider (x, *grid[static_cast<std::size_t> (i)]);
    }

    for (int i = 0; i < cells; ++i)
    {
        const auto& lo = grid[static_cast<std::size_t> (i)];
        const auto& hi = grid[static_cast<std::size_t> (i) + 1];
        if (! lo || ! hi || (*lo - target) * (*hi - target) > 0.0)
            continue;
        auto xl = static_cast<float> (i) / static_cast<float> (cells);
        auto xh = static_cast<float> (i + 1) / static_cast<float> (cells);
        const bool rising = *hi >= *lo;
        for (int it = 0; it < 40; ++it)
        {
            const auto xm = 0.5f * (xl + xh);
            const auto v = parseDisplayedNumber (parameter.getText (xm, 1024), unit);
            if (! v)
                break;
            consider (xm, *v);
            if ((*v < target) == rising)
                xl = xm;
            else
                xh = xm;
        }
    }

    best.text = parameter.getText (best.normalized, 1024);
    return best;
}

ValueSearch searchText (juce::AudioProcessorParameter& parameter, const juce::StringArray& wanted,
                        juce::StringArray& available)
{
    const auto steps = parameter.getNumSteps();
    const int cells = (parameter.isDiscrete() && steps > 1 && steps <= 4096) ? steps - 1 : 1024;
    ValueSearch contains;
    for (int i = 0; i <= cells; ++i)
    {
        const auto x = static_cast<float> (i) / static_cast<float> (cells);
        const auto text = parameter.getText (x, 1024);
        if (available.size() < 64 && ! available.contains (text))
            available.add (text);
        const auto key = normalizedKey (text);
        for (const auto& w : wanted)
        {
            const auto wk = normalizedKey (w);
            if (key == wk)
                return { x, std::numeric_limits<double>::quiet_NaN(), text, true };
            if (! contains.found && wk.isNotEmpty() && key.contains (wk))
                contains = { x, std::numeric_limits<double>::quiet_NaN(), text, true };
        }
    }
    return contains;
}

juce::var dumpParameters (PluginLoader& loader, const juce::String& path, double sampleRate, int blockSize,
                          ProcessWatchdog& watchdog)
{
    watchdog.pet (120);
    const auto description = loader.scan (path);
    auto instance = loader.instantiate (description, sampleRate, blockSize);
    instance->setNonRealtime (true);
    instance->setPlayHead (nullptr);
    instance->setRateAndBufferSizeDetails (sampleRate, blockSize);
    instance->prepareToPlay (sampleRate, blockSize);

    auto result = makeObject();
    set (result, "path", path);
    set (result, "name", description.name);
    set (result, "version", description.version);
    set (result, "manufacturer", description.manufacturerName);
    set (result, "input_channels", instance->getTotalNumInputChannels());
    set (result, "output_channels", instance->getTotalNumOutputChannels());
    set (result, "sample_rate", sampleRate);
    set (result, "latency_samples", instance->getLatencySamples());

    juce::Array<juce::var> parameters;
    const auto& source = instance->getParameters();
    for (int index = 0; index < source.size(); ++index)
    {
        auto entry = inspectParameter (*source[index], index);
        juce::Array<juce::var> samples;
        for (int k = 0; k <= 20; ++k)
        {
            const auto x = static_cast<float> (k) / 20.0f;
            auto sample = makeObject();
            set (sample, "normalized", static_cast<double> (x));
            set (sample, "text", source[index]->getText (x, 1024));
            samples.add (std::move (sample));
        }
        set (entry, "samples", std::move (samples));
        parameters.add (std::move (entry));
    }
    set (result, "parameter_count", parameters.size());
    set (result, "parameters", std::move (parameters));
    instance->releaseResources();
    return result;
}

struct BatchOptions
{
    juce::File jobsFile;
    juce::String pluginOverride;
    juce::File resultsFile;
    int blockSize = defaultBlockSize;
    bool overwrite = false;
    juce::String only;
    int jobTimeoutSeconds = 240;
};

juce::File resolveRelative (const juce::File& base, const juce::String& path)
{
    return juce::File::isAbsolutePath (path) ? juce::File (path) : base.getSiblingFile (path);
}

juce::var runBatch (PluginLoader& loader, const BatchOptions& options, ProcessWatchdog& watchdog)
{
    const auto spec = juce::JSON::parse (options.jobsFile);
    if (! spec.isObject() || ! spec["jobs"].isArray())
        throw HostError ("Jobs file must be a JSON object with a 'jobs' array: "
                         + utf8 (options.jobsFile.getFullPathName()));

    const auto pluginPath = options.pluginOverride.isNotEmpty() ? options.pluginOverride
                                                                : spec["plugin"].toString();
    if (pluginPath.isEmpty())
        throw HostError ("No plug-in: pass --plugin PATH or set 'plugin' in the jobs file");

    const auto blockSize = spec.hasProperty ("block_size") ? static_cast<int> (spec["block_size"])
                                                           : options.blockSize;
    const double warmupSeconds = spec.hasProperty ("warmup_seconds") ? static_cast<double> (spec["warmup_seconds"]) : 0.5;
    const int pumpMs = spec.hasProperty ("pump_ms") ? static_cast<int> (spec["pump_ms"]) : 150;
    if (blockSize <= 0)
        throw HostError ("block_size must be positive");

    juce::AudioFormatManager audioFormats;
    audioFormats.registerBasicFormats();

    watchdog.pet (120);
    const auto description = loader.scan (pluginPath);
    const auto* firstJob = spec["jobs"].getArray()->begin();
    double firstRate = 48000.0;
    if (firstJob != nullptr)
    {
        std::unique_ptr<juce::AudioFormatReader> probe (
            audioFormats.createReaderFor (resolveRelative (options.jobsFile, (*firstJob)["input"].toString())));
        if (probe != nullptr)
            firstRate = probe->sampleRate;
    }
    auto instance = loader.instantiate (description, firstRate, blockSize);
    instance->setNonRealtime (true);
    instance->setPlayHead (nullptr);

    const auto channels = juce::jmax (1, juce::jmax (instance->getTotalNumInputChannels(),
                                                     instance->getTotalNumOutputChannels()));
    if (instance->getTotalNumInputChannels() <= 0 || instance->getTotalNumOutputChannels() <= 0)
        throw HostError ("Only audio effects with input and output channels are supported");

    std::vector<float> defaults;
    for (auto* parameter : instance->getParameters())
        defaults.push_back (parameter->getDefaultValue());

    auto report = makeObject();
    set (report, "plugin", description.name);
    set (report, "plugin_version", description.version);
    set (report, "plugin_path", pluginPath);
    set (report, "channels", channels);
    set (report, "block_size", blockSize);
    set (report, "warmup_seconds", warmupSeconds);
    juce::Array<juce::var> jobResults;

    const auto writeReport = [&]
    {
        auto copy = report.clone();
        copy.getDynamicObject()->setProperty ("jobs", jobResults);
        const auto text = juce::JSON::toString (copy, true);
        if (! options.resultsFile.replaceWithText (text))
            throw HostError ("Cannot write results: " + utf8 (options.resultsFile.getFullPathName()));
    };

    for (const auto& job : *spec["jobs"].getArray())
    {
        watchdog.pet (options.jobTimeoutSeconds);
        const auto id = job["id"].toString();
        if (options.only.isNotEmpty() && ! id.contains (options.only))
            continue;

        auto entry = makeObject();
        set (entry, "id", id);
        const auto started = std::chrono::steady_clock::now();
        const auto outFile = resolveRelative (options.jobsFile, job["output"].toString());
        set (entry, "output", outFile.getFullPathName());

        if (outFile.existsAsFile() && ! options.overwrite)
        {
            set (entry, "status", "skipped_exists");
            jobResults.add (entry);
            writeReport();
            continue;
        }

        try
        {
            const auto inFile = resolveRelative (options.jobsFile, job["input"].toString());
            std::unique_ptr<juce::AudioFormatReader> reader (audioFormats.createReaderFor (inFile));
            if (reader == nullptr)
                throw HostError ("Cannot read input: " + utf8 (inFile.getFullPathName()));
            const auto sampleRate = reader->sampleRate;
            const auto inputFrames = reader->lengthInSamples;
            set (entry, "sample_rate", sampleRate);
            set (entry, "input_frames", static_cast<double> (inputFrames));

            // 1. clean slate: all parameters back to their defaults.
            instance->releaseResources();
            {
                int index = 0;
                for (auto* parameter : instance->getParameters())
                {
                    if (std::abs (parameter->getValue() - defaults[static_cast<std::size_t> (index)]) > 1.0e-6f)
                        parameter->setValueNotifyingHost (defaults[static_cast<std::size_t> (index)]);
                    ++index;
                }
            }
            pumpEvents (pumpMs);

            // 2. apply the settings, in file order (shape before slope, etc.).
            juce::Array<juce::var> applied;
            juce::Array<juce::var> warnings;
            for (const auto& setting : *job["settings"].getArray())
            {
                try
                {
                    const auto key = setting["param"].toString();
                    auto* parameter = findParameter (*instance, key);
                    auto row = makeObject();
                    set (row, "param", key);
                    set (row, "resolved_name", parameter->getName (1024));
                    set (row, "id", parameterId (*parameter));
                    if (setting.hasProperty ("logical"))
                        set (row, "logical", setting["logical"]);

                    ValueSearch chosen;
                    if (setting.hasProperty ("normalized"))
                    {
                        chosen.normalized = static_cast<float> (static_cast<double> (setting["normalized"]));
                        chosen.found = true;
                    }
                    else if (setting.hasProperty ("text"))
                    {
                        juce::StringArray wanted;
                        if (const auto* arr = setting["text"].getArray())
                            for (const auto& t : *arr)
                                wanted.add (t.toString());
                        else
                            wanted.add (setting["text"].toString());
                        juce::StringArray available;
                        chosen = searchText (*parameter, wanted, available);
                        if (! chosen.found && setting.hasProperty ("fallback_normalized"))
                        {
                            // On/off style parameters whose display text is not guessable.
                            chosen.normalized = static_cast<float> (static_cast<double> (setting["fallback_normalized"]));
                            chosen.found = true;
                            warnings.add ("'" + key + "': no text matched, used fallback_normalized (offers: "
                                          + available.joinIntoString (" | ") + ")");
                        }
                        if (! chosen.found)
                            throw HostError ("Parameter '" + utf8 (key) + "' has no displayed value matching '"
                                             + utf8 (wanted.joinIntoString ("' / '")) + "'; it offers: "
                                             + utf8 (available.joinIntoString (" | ")));
                        set (row, "requested_text", wanted.joinIntoString (" / "));
                    }
                    else if (setting.hasProperty ("real"))
                    {
                        const auto target = static_cast<double> (setting["real"]);
                        const auto unit = setting["unit"].toString();
                        chosen = searchReal (*parameter, target, unit);
                        if (! chosen.found)
                            throw HostError ("Parameter '" + utf8 (key) + "' shows no numeric text");
                        set (row, "requested_real", target);
                        set (row, "achieved_real", chosen.achieved);
                        const auto tolerance = juce::jmax (0.02 * std::abs (target), 0.05);
                        if (std::abs (chosen.achieved - target) > tolerance)
                            warnings.add ("'" + key + "': requested " + juce::String (target) + ", closest displayed "
                                          + chosen.text + " (value out of range or coarse display)");
                    }
                    else if (setting.hasProperty ("default"))
                    {
                        chosen.normalized = parameter->getDefaultValue();
                        chosen.found = true;
                    }
                    else
                        throw HostError ("Setting for '" + utf8 (key) + "' needs normalized, text, real or default");

                    parameter->setValueNotifyingHost (chosen.normalized);
                    set (row, "normalized", static_cast<double> (chosen.normalized));
                    applied.add (std::move (row));
                    pumpEvents (20);
                }
                catch (const HostError& error)
                {
                    // "optional": true marks housekeeping globals (Character, Auto Gain, ...) whose
                    // display text we cannot guess; a miss is recorded, not fatal.
                    if (! static_cast<bool> (setting["optional"]))
                        throw;
                    warnings.add ("optional setting '" + setting["param"].toString() + "' skipped: " + error.what());
                }
            }
            pumpEvents (pumpMs);

            // 3. prepare at the render rate (mode changes can alter latency), warm up the
            //    parameter smoothers with silence, then read the settled latency.
            instance->setRateAndBufferSizeDetails (sampleRate, blockSize);
            instance->prepareToPlay (sampleRate, blockSize);
            const int latencyAtPrepare = instance->getLatencySamples();
            juce::AudioBuffer<float> buffer (channels, blockSize);
            juce::MidiBuffer midi;
            const auto warmupFrames = static_cast<juce::int64> (std::ceil (warmupSeconds * sampleRate));
            for (juce::int64 done = 0; done < warmupFrames; done += blockSize)
            {
                buffer.clear();
                instance->processBlock (buffer, midi);
            }
            pumpEvents (20);
            const int latency = instance->getLatencySamples();
            set (entry, "latency_at_prepare", latencyAtPrepare);
            set (entry, "latency_samples", latency);

            // 4. read-back of whatever the job wants displayed (e.g. default Q of a new band).
            juce::Array<juce::var> readback;
            if (const auto* names = job["readback"].getArray())
                for (const auto& name : *names)
                {
                    auto* parameter = findParameter (*instance, name.toString());
                    auto row = makeObject();
                    set (row, "param", name.toString());
                    set (row, "normalized", static_cast<double> (parameter->getValue()));
                    set (row, "text", parameter->getCurrentValueAsText());
                    readback.add (std::move (row));
                }
            for (auto& row : applied)
            {
                auto* parameter = findParameter (*instance, row["param"].toString());
                set (row, "text", parameter->getCurrentValueAsText());
            }

            // 5. render: input, then zeros for tail + reported latency.
            const auto tailSamples = static_cast<juce::int64> (
                std::ceil (static_cast<double> (job["tail_seconds"]) * sampleRate));
            const auto totalFrames = inputFrames + tailSamples + latency;
            juce::AudioBuffer<float> input (static_cast<int> (reader->numChannels), static_cast<int> (inputFrames));
            if (! reader->read (&input, 0, static_cast<int> (inputFrames), 0, true, true))
                throw HostError ("Failed while reading input audio");

            juce::AudioBuffer<float> rendered (channels, static_cast<int> (totalFrames));
            rendered.clear();
            for (juce::int64 pos = 0; pos < totalFrames; pos += blockSize)
            {
                const auto block = static_cast<int> (juce::jmin<juce::int64> (blockSize, totalFrames - pos));
                buffer.setSize (channels, block, false, false, true);
                buffer.clear();
                if (pos < inputFrames)
                {
                    const auto readable = static_cast<int> (juce::jmin<juce::int64> (block, inputFrames - pos));
                    for (int c = 0; c < channels; ++c)
                        buffer.copyFrom (c, 0, input, c < input.getNumChannels() ? c : 0,
                                         static_cast<int> (pos), readable);
                }
                midi.clear();
                instance->processBlock (buffer, midi);
                for (int c = 0; c < channels; ++c)
                    rendered.copyFrom (c, static_cast<int> (pos), buffer, c, 0, block);
                if ((pos / blockSize) % 64 == 0)
                    watchdog.pet (options.jobTimeoutSeconds);
            }
            set (entry, "latency_after_render", instance->getLatencySamples());

            bool finite = true;
            for (int c = 0; c < channels && finite; ++c)
                for (int n = 0; n < rendered.getNumSamples(); ++n)
                    if (! std::isfinite (rendered.getSample (c, n)))
                    {
                        finite = false;
                        break;
                    }
            if (! finite)
                throw HostError ("Plug-in produced non-finite samples");

            if (! outFile.getParentDirectory().createDirectory())
                throw HostError ("Cannot create output directory");
            juce::TemporaryFile temporary (outFile);
            std::unique_ptr<juce::OutputStream> stream = temporary.getFile().createOutputStream();
            if (stream == nullptr)
                throw HostError ("Cannot open output audio: " + utf8 (outFile.getFullPathName()));
            juce::WavAudioFormat wav;
            const auto writerOptions = juce::AudioFormatWriterOptions()
                .withSampleRate (sampleRate)
                .withNumChannels (channels)
                .withBitsPerSample (32)
                .withSampleFormat (juce::AudioFormatWriterOptions::SampleFormat::floatingPoint);
            auto writer = wav.createWriterFor (stream, writerOptions);
            if (writer == nullptr)
                throw HostError ("Cannot create 32-bit float WAV writer");
            if (! writer->writeFromAudioSampleBuffer (rendered, 0, rendered.getNumSamples()))
                throw HostError ("Failed while writing output audio");
            writer.reset();
            if (! temporary.overwriteTargetFileWithTemporary())
                throw HostError ("Could not replace output file");

            set (entry, "output_frames", static_cast<double> (totalFrames));
            set (entry, "status", "ok");
            set (entry, "applied", std::move (applied));
            set (entry, "warnings", std::move (warnings));
            set (entry, "readback", std::move (readback));
            instance->releaseResources();
        }
        catch (const std::exception& error)
        {
            set (entry, "status", "error");
            set (entry, "error", juce::String (error.what()));
            std::cerr << "ReferencePluginHost: job " << utf8 (id) << " failed: " << error.what() << '\n';
            instance->releaseResources();
        }
        set (entry, "seconds", std::chrono::duration<double> (std::chrono::steady_clock::now() - started).count());
        jobResults.add (entry);
        writeReport();
        std::cerr << "ReferencePluginHost: " << utf8 (id) << " -> " << utf8 (entry["status"].toString()) << '\n';
    }

    writeReport();
    set (report, "jobs", jobResults);
    return report;
}

void printUsage()
{
    std::cerr
        << "Usage:\n"
        << "  ReferencePluginHost --inspect PLUGIN_PATH [--block-size N]\n"
        << "  ReferencePluginHost --render PLUGIN_PATH INPUT.wav OUTPUT.wav [options]\n"
        << "  ReferencePluginHost --dump-params PLUGIN_PATH OUT.json [--sample-rate N] [--block-size N]\n"
        << "  ReferencePluginHost --batch JOBS.json [--plugin PATH] [--results FILE] [--only SUBSTR]\n"
        << "                      [--overwrite] [--job-timeout SECONDS] [--block-size N]\n"
        << "\nRender options:\n"
        << "  --set ID_OR_NAME=NORMALIZED   Set a parameter in [0, 1] (repeatable)\n"
        << "  --tail-seconds N              Append zero input for effect decay\n"
        << "  --trim-latency                Drop the reported initial latency\n"
        << "  --block-size N                Offline process block size (default 512)\n"
        << "  --overwrite                   Replace an existing output after render succeeds\n"
        << "\nThe process exits 124 after 30 seconds so a blocked third-party loader is bounded.\n"
        << "Without --trim-latency, output is input + tail and retains plug-in delay.\n"
        << "With --trim-latency, the host processes extra latency samples, drops the initial\n"
        << "reported latency, and still writes exactly input + tail frames. Transport is null.\n";
}

int run (const juce::StringArray& arguments, ProcessWatchdog& watchdog)
{
    if (arguments.isEmpty() || arguments[0] == "--help" || arguments[0] == "-h")
    {
        printUsage();
        return arguments.isEmpty() ? 2 : 0;
    }

    PluginLoader loader;
    if (arguments[0] == "--inspect")
    {
        if (arguments.size() < 2)
            throw HostError ("--inspect requires a plug-in path");

        auto blockSize = defaultBlockSize;
        for (int index = 2; index < arguments.size(); ++index)
        {
            if (arguments[index] == "--block-size" && index + 1 < arguments.size())
                blockSize = arguments[++index].getIntValue();
            else
                throw HostError ("Unknown argument: " + utf8 (arguments[index]));
        }
        if (blockSize <= 0)
            throw HostError ("Block size must be positive");

        std::cout << utf8 (juce::JSON::toString (
            inspectPlugin (loader, arguments[1], blockSize), true)) << '\n';
        return 0;
    }

    if (arguments[0] == "--render")
    {
        if (arguments.size() < 4)
            throw HostError ("--render requires PLUGIN_PATH INPUT.wav OUTPUT.wav");
        RenderOptions options;
        options.pluginPath = arguments[1];
        options.inputFile = juce::File (arguments[2]);
        options.outputFile = juce::File (arguments[3]);
        for (int index = 4; index < arguments.size(); ++index)
        {
            if (arguments[index] == "--set" && index + 1 < arguments.size())
                options.settings.push_back (parseSetting (arguments[++index]));
            else if (arguments[index] == "--tail-seconds" && index + 1 < arguments.size())
                options.tailSeconds = arguments[++index].getDoubleValue();
            else if (arguments[index] == "--block-size" && index + 1 < arguments.size())
                options.blockSize = arguments[++index].getIntValue();
            else if (arguments[index] == "--trim-latency")
                options.trimLatency = true;
            else if (arguments[index] == "--overwrite")
                options.overwrite = true;
            else
                throw HostError ("Unknown argument: " + utf8 (arguments[index]));
        }
        if (options.blockSize <= 0)
            throw HostError ("Block size must be positive");
        if (! std::isfinite (options.tailSeconds) || options.tailSeconds < 0.0)
            throw HostError ("Tail seconds must be finite and non-negative");

        std::cout << utf8 (juce::JSON::toString (renderPlugin (loader, options), true)) << '\n';
        return 0;
    }

    if (arguments[0] == "--dump-params")
    {
        if (arguments.size() < 3)
            throw HostError ("--dump-params requires PLUGIN_PATH OUT.json");
        double sampleRate = 48000.0;
        auto blockSize = defaultBlockSize;
        for (int index = 3; index < arguments.size(); ++index)
        {
            if (arguments[index] == "--sample-rate" && index + 1 < arguments.size())
                sampleRate = arguments[++index].getDoubleValue();
            else if (arguments[index] == "--block-size" && index + 1 < arguments.size())
                blockSize = arguments[++index].getIntValue();
            else
                throw HostError ("Unknown argument: " + utf8 (arguments[index]));
        }
        const auto dump = dumpParameters (loader, arguments[1], sampleRate, blockSize, watchdog);
        const juce::File outFile (arguments[2]);
        if (! outFile.getParentDirectory().createDirectory()
            || ! outFile.replaceWithText (juce::JSON::toString (dump, true)))
            throw HostError ("Cannot write " + utf8 (outFile.getFullPathName()));
        std::cout << "wrote " << utf8 (outFile.getFullPathName()) << " (" << static_cast<int> (dump["parameter_count"])
                  << " parameters, latency " << static_cast<int> (dump["latency_samples"]) << " samples)\n";
        return 0;
    }

    if (arguments[0] == "--batch")
    {
        if (arguments.size() < 2)
            throw HostError ("--batch requires JOBS.json");
        BatchOptions options;
        options.jobsFile = juce::File (arguments[1]);
        options.resultsFile = options.jobsFile.withFileExtension ("results.json");
        for (int index = 2; index < arguments.size(); ++index)
        {
            if (arguments[index] == "--plugin" && index + 1 < arguments.size())
                options.pluginOverride = arguments[++index];
            else if (arguments[index] == "--results" && index + 1 < arguments.size())
                options.resultsFile = juce::File (arguments[++index]);
            else if (arguments[index] == "--only" && index + 1 < arguments.size())
                options.only = arguments[++index];
            else if (arguments[index] == "--job-timeout" && index + 1 < arguments.size())
                options.jobTimeoutSeconds = arguments[++index].getIntValue();
            else if (arguments[index] == "--block-size" && index + 1 < arguments.size())
                options.blockSize = arguments[++index].getIntValue();
            else if (arguments[index] == "--overwrite")
                options.overwrite = true;
            else
                throw HostError ("Unknown argument: " + utf8 (arguments[index]));
        }
        const auto report = runBatch (loader, options, watchdog);
        int ok = 0, failed = 0, skipped = 0;
        for (const auto& job : *report["jobs"].getArray())
        {
            const auto status = job["status"].toString();
            if (status == "ok") ++ok;
            else if (status == "error") ++failed;
            else ++skipped;
        }
        std::cout << "batch done: " << ok << " ok, " << failed << " failed, " << skipped << " skipped; results "
                  << utf8 (options.resultsFile.getFullPathName()) << '\n';
        return failed == 0 ? 0 : 3;
    }

    throw HostError ("First argument must be --inspect, --render, --dump-params or --batch");
}
} // namespace

int main (int argc, char* argv[])
{
    juce::ScopedJuceInitialiser_GUI juceInitialiser;
    ProcessWatchdog watchdog (defaultTimeoutSeconds);
    juce::StringArray arguments;
    for (int index = 1; index < argc; ++index)
        arguments.add (juce::String::fromUTF8 (argv[index]));

    try
    {
        return run (arguments, watchdog);
    }
    catch (const std::exception& error)
    {
        std::cerr << "ReferencePluginHost: " << error.what() << '\n';
        return 1;
    }
}
