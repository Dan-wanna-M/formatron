"""
This module integrates the ExLlamaV2 library by providing convenience utilities.
"""
import typing
from copy import copy, deepcopy
import kbnf
import torch
from exllamav2 import ExLlamaV2Tokenizer, ExLlamaV2
from exllamav2.generator.base import ExLlamaV2Filter
from formatron.config import EngineGenerationConfig
from formatron.formatter import FormatterBase, FormatterBuilder
from formatron.integrations.utils import get_original_characters, default_mask_logits_fn, get_bit_mask


__all__ = ["create_engine_vocabulary", "create_formatter_filter", "FormatterFilter"]
def create_engine_vocabulary(tokenizer: ExLlamaV2Tokenizer,
                             vocab_processors: typing.Optional[list[typing.Callable]] = None) -> kbnf.Vocabulary:
    """
    Create a vocabulary for the KBNF engine.
    Args:
        tokenizer: The tokenizer.
        vocab_processors: List of callables with signature (token_to_char: typing.Dict[bytes, bytes])->None.
            Callables can be used to "unmangle" encoded characters to original characters. If None, processors will be auto-detected.
    """
    assert hasattr(tokenizer.tokenizer_model, "vocab"), (f"tokenizer({tokenizer})"
                                                         f" with tokenizer_model({tokenizer.tokenizer_model})"
                                                         f" does not have vocab attribute!")
    vocab = {tokenizer.tokenizer_model.id_to_piece(
        i): i for i in range(tokenizer.tokenizer_model.vocab_size())}
    new_vocab = get_original_characters(vocab, vocab_processors)
    return kbnf.Vocabulary({k: kbnf.Token(v) for k, v in new_vocab.items()},
                           {v: k for k, v in vocab.items()})


def create_formatter_filter(model: ExLlamaV2, tokenizer: ExLlamaV2Tokenizer,
                            formatter_builder: FormatterBuilder,
                            engine_config: EngineGenerationConfig = None,
                            vocab_processors: typing.Optional[list[typing.Callable]] = None) -> ExLlamaV2Filter:
    """
    Create a formatter filter for the ExLlamaV2 engine.
    Args:
        model: The ExLlamaV2 model.
        tokenizer: The ExLlamaV2 tokenizer.
        formatter_builder: The formatter builder.
        engine_config: The engine generation configuration.
        vocab_processors: List of callables with signature (token_to_char: typing.Dict[bytes, bytes])->None.
            Callables can be used to "unmangle" encoded characters to original characters. If None, processors will be auto-detected.
    """
    vocab = create_engine_vocabulary(tokenizer, vocab_processors)
    f = formatter_builder.build(
        vocab, lambda tokens: tokenizer.decode(torch.tensor(tokens)))
    return FormatterFilter(model, tokenizer, f, engine_config)


class FormatterFilter(ExLlamaV2Filter):
    """
    ExLlamaV2Filter that uses a formatter to mask logits.
    """

    def __init__(self, model, tokenizer, formatter: FormatterBase,
                 config: EngineGenerationConfig|None = None):
        super().__init__(model, tokenizer)
        self._formatter = formatter
        if config is None:
            config = EngineGenerationConfig()
        self._config = config
        self._pass_tokens = set()
        self.eos_logits = None
        self._mask_logits_fn = default_mask_logits_fn
        self._bit_mask = None

    def is_completed(self) -> bool:
        """
        Check if the formatter is completed.
        """
        return self._formatter.is_completed()

    def clone(self, c=None) -> "FormatterFilter":
        if c is None:
            c = FormatterFilter.__new__(FormatterFilter)
        c.model = self.model
        c.tokenizer = self.tokenizer
        c.sequence_str = self.sequence_str
        # formatter does not have mutable public state anyway
        c._formatter = copy(self._formatter)
        c._config = deepcopy(self._config)
        c._pass_tokens = self._pass_tokens
        return c

    def begin(self, prefix_str: str) -> None:
        if self._config.reset_at_beginning:
            self._formatter.reset()
        if self._config.read_prompt:
            prompt = prefix_str.encode("utf-8")
            self._formatter.accept_bytes(prompt)

    def reset(self) -> None:
        self._formatter.reset()

    def feed(self, token: int):
        if self._formatter.is_completed():
            return None
        self._formatter.accept_token(token)

    # adapted from https://github.com/Dan-wanna-M/formatron/issues/14
    # Old version for compatibility
    def next_set(self) -> typing.Tuple[typing.Set[int], typing.Set[int]]:
        if self._formatter.is_completed():
            return {self.tokenizer.eos_token_id}, {self.tokenizer.eos_token_id}
        self._formatter.compute_allowed_tokens()
        self._pass_tokens.clear()
        self._pass_tokens.update(self._formatter.get_allowed_tokens_since_last_computation())
        return self._pass_tokens, set()

    # adapted from https://github.com/Dan-wanna-M/formatron/issues/14
    def next(self) -> typing.Tuple[typing.Sequence[int], typing.Sequence[int]]:
        # Kludge to maintain compatibility with exllamav2 <= 0.2.0
        if not hasattr(self, "allow_return_type_list"):
            return self.next_set()
        if self._formatter.is_completed():
            return [self.tokenizer.eos_token_id], [self.tokenizer.eos_token_id]
        self._formatter.compute_allowed_tokens()
        return self._formatter.get_allowed_tokens_since_last_computation(), []
    
    # adapted from https://github.com/Dan-wanna-M/formatron/issues/14
    def use_background_worker(self) -> bool:
        return True

    # Used by ExLlamaV2 > 0.2.3
    def can_mask_logits(self) -> bool:
        return True

    def prepare_logit_mask(self):
        self._formatter.compute_allowed_tokens()
        return True

    def mask_logits(self, logits: torch.Tensor) -> torch.Tensor:
        if self._bit_mask is None:
            self._bit_mask = get_bit_mask(logits)
        if self._formatter.is_completed():
            if self.eos_logits is None:
                self.eos_logits = torch.full_like(logits, float("-inf"))
                self.eos_logits[self.tokenizer.eos_token_id] = 0
            return self.eos_logits
        return self._mask_logits_fn(self._bit_mask, self._formatter, logits)

    @property
    def formatter_captures(self) -> dict[str, typing.Any]:
        """
        Get the captures of the formatter.
        """
        return self._formatter.captures


def create_formatter_filters(formatter_builders: typing.Union[FormatterBuilder, list[FormatterBuilder]],
                             model: ExLlamaV2,
                             tokenizer: ExLlamaV2Tokenizer,
                             num_filters: typing.Optional[int] = None,
                             engine_config: EngineGenerationConfig = None,
                             vocab_processors: typing.Optional[list[typing.Callable]] = None) -> list[list[FormatterFilter]]:
    """
    Create multiple formatter filters with shared vocabulary.
    """
    # Normalize input to list of builders
    if isinstance(formatter_builders, list):
        builders = formatter_builders
        if num_filters is not None and len(builders) != num_filters:
            raise ValueError(f"num_filters ({num_filters}) doesn't match formatter_builders length ({len(builders)})")
    else:
        if num_filters is None or num_filters <= 0:
            raise ValueError("num_filters must be positive when using single formatter_builder")
        builders = [formatter_builders] * num_filters

    vocab = create_engine_vocabulary(tokenizer, vocab_processors)
    decode_fn = lambda tokens: tokenizer.decode(torch.tensor(tokens))

    # For single builder case, build formatter once
    if not isinstance(formatter_builders, list):
        formatter = formatter_builders.build(vocab, decode_fn)
        return [[FormatterFilter(model, tokenizer, copy.deepcopy(formatter), engine_config)]
                for _ in range(num_filters)]

    # For multiple builders, build each one
    filters = []
    for builder in builders:
        formatter = builder.build(vocab, decode_fn)
        filters.append([FormatterFilter(model, tokenizer, formatter, engine_config)])

    return filters
