"""A tiny synthetic training job for checking checkpoint and resume behavior."""


def build_trainer():
    import torch
    from transformers import GPT2Config, GPT2LMHeadModel, Trainer, TrainingArguments, set_seed

    class Tokens(torch.utils.data.Dataset):
        def __len__(self):
            return 256

        def __getitem__(self, index):
            tokens = (torch.arange(16) + index) % 31 + 1
            return {"input_ids": tokens, "labels": tokens.clone()}

    set_seed(42)
    model = GPT2LMHeadModel(GPT2Config(vocab_size=32, n_positions=16, n_layer=1, n_head=2, n_embd=32))
    return Trainer(
        model=model,
        args=TrainingArguments(output_dir="output", per_device_train_batch_size=8, report_to="none"),
        train_dataset=Tokens(),
    )
